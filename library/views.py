import csv
import logging
import shutil
import sqlite3
import tempfile
import uuid
from contextlib import closing
from datetime import date, timedelta
from io import StringIO, TextIOWrapper
from urllib.parse import quote_plus

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.auth.forms import SetPasswordForm, PasswordChangeForm
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.db.models import Count, Max, Q, Prefetch, F, Value
from django.db.models.functions import Coalesce, NullIf
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe
from django.views.decorators.http import require_GET, require_POST

from .forms import (
    BookForm,
    BookEditForm,
    BorrowerCsvImportForm,
    BorrowerForm,
    CheckoutForm,
    CopyForm,
    CopyEditForm,
    CsvImportForm,
    FetchCoversForm,
    LoanBorrowerCorrectionForm,
    PhotoCirculationForm,
    PhotoIntakeForm,
    ReturnForm,
    SchoolProfileForm,
    StaffAccountCreationForm,
    StaffAccountEditForm,
    EmployeePositionForm,
    SchoolClassForm,
    UserPreferenceForm,
    UserWorkflowForm,
    default_form_due_date,
)
from .catalog_import import import_catalog_rows
from .models import Book, Borrower, Copy, Loan, SchoolProfile, EmployeePosition, SchoolClass, SchoolYear, UserPreference
from . import school_year as school_year_service
from .csv_templates import csv_columns
from .borrower_import import import_borrower_rows, preview_borrower_rows
from .photo_intake import MetadataLookupError, clean_isbn, decode_barcodes_from_image, decode_isbn_from_image, download_cover_by_isbn, is_valid_isbn, lookup_book_by_isbn
from .qr import svg_qr


CIRCULATION_SALT = "shelf-school-circulation"
MAX_CHECKOUT_BOOKS = 20
logger = logging.getLogger(__name__)


def _require_system_administrator(request):
    if not request.user.is_superuser:
        raise PermissionDenied("Seul un administrateur système peut gérer les comptes du personnel.")


def _uuid_from_code(value, prefix):
    value = value.strip()
    if ":" in value:
        found_prefix, value = value.split(":", 1)
        if found_prefix.upper() != prefix:
            raise ValueError(f"Code {prefix} attendu")
    return uuid.UUID(value.strip())


def _next_copy_number(book):
    highest = book.copies.aggregate(max_copy=Max("copy_number"))["max_copy"] or 0
    return highest + 1


def _attach_intake_cover(book, isbn, uploaded_photo):
    if isbn:
        downloaded = download_cover_by_isbn(isbn)
        if downloaded:
            content, extension = downloaded
            book.cover_image.save(f"{isbn}.{extension}", ContentFile(content), save=False)
    else:
        book.cover_image = uploaded_photo


def _copy_from_photo(uploaded_file, action):
    codes = decode_barcodes_from_image(uploaded_file)
    for code in codes:
        value = (code or "").strip()
        if value.upper().startswith("COPY:"):
            try:
                return Copy.objects.select_related("book").get(pk=_uuid_from_code(value, "COPY"))
            except (ValueError, Copy.DoesNotExist):
                continue

    isbn = ""
    for code in codes:
        candidate = clean_isbn(code)
        if candidate.startswith(("978", "979")) and len(candidate) == 13:
            isbn = candidate
            break
    if not isbn:
        raise ValueError("Aucun QR code d'exemplaire ni code-barres ISBN n'a été détecté sur la photo.")

    books = Book.objects.filter(Q(isbn13=isbn) | Q(isbn10=isbn)).distinct()
    if not books.exists():
        raise ValueError(f"Aucun livre du catalogue n'a l'ISBN {isbn}.")
    copies = Copy.objects.select_related("book").filter(book__in=books)
    if action == PhotoCirculationForm.Action.CHECKOUT:
        copies = copies.filter(status=Copy.Status.AVAILABLE)
    else:
        copies = copies.filter(status=Copy.Status.CHECKED_OUT, loans__return_date__isnull=True).distinct()
    count = copies.count()
    if count == 1:
        return copies.get()
    if count == 0:
        raise ValueError(f"Aucun exemplaire correspondant n'est disponible pour l'ISBN {isbn}.")
    raise ValueError(f"L'ISBN {isbn} correspond à plusieurs exemplaires. Utilisez le QR code de l'étiquette.")


def _perform_circulation(copy, borrower, action, due_date=None):
    if action == PhotoCirculationForm.Action.CHECKOUT:
        if copy.status != Copy.Status.AVAILABLE or copy.loans.filter(return_date__isnull=True).exists():
            raise ValueError("Cet exemplaire n'est plus disponible pour un prêt.")
        Loan.objects.create(copy=copy, borrower=borrower, due_date=due_date or default_form_due_date())
        copy.status = Copy.Status.CHECKED_OUT
        copy.save(update_fields=["status"])
        return f"{copy.book.title} prêté à {borrower.full_name}."

    loan = copy.loans.filter(return_date__isnull=True).select_related("borrower").first()
    if loan is None:
        raise ValueError("Cet exemplaire n'a plus d'emprunt en cours à rendre.")
    if loan.borrower_id != borrower.id:
        raise ValueError("Cet exemplaire est emprunté par un autre emprunteur.")
    loan.return_date = timezone.localdate()
    loan.save(update_fields=["return_date"])
    copy.status = Copy.Status.ARCHIVED if copy.archived_on else Copy.Status.AVAILABLE
    copy.save(update_fields=["status"])
    return f"{copy.book.title} rendu par {borrower.full_name}."


def _circulation_payload(token):
    payload = signing.loads(token, salt=CIRCULATION_SALT, max_age=600)
    action = payload.get("action")
    copy_ids = payload.get("copy_ids")
    if action not in PhotoCirculationForm.Action.values:
        raise ValueError("Cette confirmation n'est pas valide.")
    if not isinstance(copy_ids, list) or not copy_ids or len(copy_ids) > MAX_CHECKOUT_BOOKS:
        raise ValueError("Cette confirmation n'est pas valide.")
    if len(copy_ids) != len(set(copy_ids)):
        raise ValueError("Le même livre apparaît plusieurs fois.")
    return payload


def _ordered_copies(copy_ids, *, lock=False):
    copies = Copy.objects.select_related("book")
    if lock:
        copies = copies.select_for_update()
    by_id = {str(copy.id): copy for copy in copies.filter(pk__in=copy_ids)}
    if len(by_id) != len(copy_ids):
        raise ValueError("Un des livres sélectionnés n'existe plus.")
    return [by_id[copy_id] for copy_id in copy_ids]


def _checkout_confirmation(request, form, payload):
    borrower = Borrower.objects.get(pk=payload["borrower_id"])
    copies = _ordered_copies(payload["copy_ids"])
    token = signing.dumps(payload, salt=CIRCULATION_SALT)
    return render(
        request,
        "library/photo_circulation.html",
        _circulation_context(
            form,
            confirmation=True,
            confirmation_token=token,
            copies=copies,
            borrower=borrower,
            action=PhotoCirculationForm.Action.CHECKOUT,
            due_date=payload["due_date"],
        ),
    )


def _checkout_scan(request, form, payload):
    copies = _ordered_copies(payload["copy_ids"])
    token = signing.dumps(payload, salt=CIRCULATION_SALT)
    if not form.is_bound:
        form.initial["basket_token"] = token
    return render(
        request,
        "library/photo_circulation.html",
        _circulation_context(
            form,
            resume_checkout=True,
            basket_token=token,
            basket_copies=copies,
            basket_count=len(copies),
        ),
    )


def _circulation_context(form, **extra):
    borrower_id = form.data.get("borrower") if form.is_bound else form.initial.get("borrower")
    try:
        borrower_id = uuid.UUID(str(borrower_id)) if borrower_id else None
    except (TypeError, ValueError):
        borrower_id = None
    selected_borrower = Borrower.objects.filter(pk=borrower_id).first() if borrower_id else None
    context = {
        "form": form,
        "has_borrowers": Borrower.objects.filter(Q(active=True) | Q(loans__return_date__isnull=True)).exists(),
        "selected_borrower": selected_borrower,
    }
    context.update(extra)
    return context


@staff_member_required(login_url="staff_login")
def dashboard(request):
    active_loans = Loan.objects.filter(return_date__isnull=True)
    total_copies = Copy.objects.exclude(status=Copy.Status.ARCHIVED).count()
    available_copies = Copy.objects.filter(status=Copy.Status.AVAILABLE).count()
    unavailable_copies = Copy.objects.filter(status=Copy.Status.DAMAGED).count()
    today = timezone.localdate()
    circulation_days = []
    for days_ago in range(6, -1, -1):
        day = today - timedelta(days=days_ago)
        circulation_days.append(
            {
                "date": day,
                "checkouts": Loan.objects.filter(checkout_date=day).count(),
                "returns": Loan.objects.filter(return_date=day).count(),
            }
        )
    max_daily_activity = max(
        [item["checkouts"] for item in circulation_days] + [item["returns"] for item in circulation_days] + [1]
    )
    context = {
        "total_books": Book.objects.filter(archived_on__isnull=True).count(),
        "total_copies": total_copies,
        "available_copies": available_copies,
        "unavailable_copies": unavailable_copies,
        "available_percent": round((available_copies / total_copies) * 100) if total_copies else 0,
        "borrowed_percent": round((active_loans.count() / total_copies) * 100) if total_copies else 0,
        "unavailable_percent": round((unavailable_copies / total_copies) * 100) if total_copies else 0,
        "borrowed_books": active_loans.count(),
        "overdue_books": active_loans.filter(due_date__lt=timezone.localdate()).count(),
        "previous_year_open_loans": school_year_service.open_loans_from_previous_years().count(),
        "circulation_days": circulation_days,
        "max_daily_activity": max_daily_activity,
        "recent_books": Book.objects.order_by("-created_at")[:6],
        "recent_loans": Loan.objects.select_related("copy__book", "borrower__school_class").order_by("-checkout_date")[:8],
        "setup_needed": not SchoolProfile.current().setup_completed,
    }
    return render(request, "library/dashboard.html", context)


@require_GET
def public_catalog(request, pk=None):
    all_copies = Copy.objects.exclude(status=Copy.Status.ARCHIVED).order_by("shelf_location", "copy_number")
    shelf = request.GET.get("shelf", "").strip() if not pk else ""
    language = request.GET.get("language", "").strip()
    available_only = request.GET.get("available") == "1"
    copies = all_copies.filter(shelf_location=shelf) if shelf else all_copies
    books = Book.objects.filter(copies__in=copies).distinct().annotate(
        public_available=Count("copies", filter=Q(copies__status=Copy.Status.AVAILABLE), distinct=True),
    ).prefetch_related(Prefetch("copies", queryset=copies, to_attr="public_copies"))
    if pk:
        book = get_object_or_404(books, pk=pk)
        return render(request, "library/public_book.html", {"book": book})
    query = request.GET.get("q", "").strip()
    if language:
        books = books.filter(language=language)
    if available_only:
        books = books.filter(public_available__gt=0)
    if query:
        isbn = clean_isbn(query)
        match = Q(title__icontains=query) | Q(authors__icontains=query) | Q(topics__icontains=query) | Q(copies__shelf_location__icontains=query)
        if len(isbn) in (10, 13):
            match |= Q(isbn13__icontains=isbn) | Q(isbn10__icontains=isbn)
        books = books.filter(match).distinct()
    sort = request.GET.get("sort", "title")
    fields = {"title": "title", "author": "authors", "availability": "-public_available"}
    if sort not in fields:
        sort = "title"
    page = Paginator(books.order_by(fields[sort], "title", "pk"), 24).get_page(request.GET.get("page"))
    for book in page:
        book.public_locations = list(dict.fromkeys(copy.shelf_location for copy in book.public_copies if copy.shelf_location))
    pagination = request.GET.copy()
    pagination.pop("page", None)
    return render(request, "library/public_catalog.html", {
        "catalog": page, "query": query, "sort": sort,
        "shelf": shelf, "language": language, "available_only": available_only,
        "shelves": all_copies.exclude(shelf_location="").order_by("shelf_location").values_list("shelf_location", flat=True).distinct(),
        "languages": Book.objects.filter(copies__in=all_copies).exclude(language="").order_by("language").values_list("language", flat=True).distinct(),
        "pagination_query": pagination.urlencode(),
    })


@staff_member_required(login_url="staff_login")
def book_list(request):
    query = request.GET.get("q", "").strip()
    sort = request.GET.get("sort", "title")
    direction = request.GET.get("direction", "asc")
    sort_fields = {
        "title": ("title",),
        "author": ("authors",),
        "isbn": ("isbn13", "isbn10"),
        "availability": ("available_count",),
        "copies": ("copy_count",),
        "cover": ("cover_image",),
        "catalog_status": ("needs_information",),
    }
    if sort not in sort_fields:
        sort = "title"
    if direction not in {"asc", "desc"}:
        direction = "asc"
    show_archived = request.GET.get("archived") == "1"
    books = Book.objects.filter(archived_on__isnull=not show_archived).annotate(
        copy_count=Count("copies"),
        available_count=Count("copies", filter=Q(copies__status=Copy.Status.AVAILABLE)),
    )
    if query:
        books = books.filter(
            Q(title__icontains=query)
            | Q(subtitle__icontains=query)
            | Q(authors__icontains=query)
            | Q(isbn10__icontains=query)
            | Q(isbn13__icontains=query)
            | Q(publisher__icontains=query)
            | Q(category__icontains=query)
            | Q(topics__icontains=query)
            | Q(montessori_levels__icontains=query)
            | Q(suggested_age_range__icontains=query)
            | Q(suggested_reading_level__icontains=query)
            | Q(copies__shelf_location__icontains=query)
            | Q(copies__status__icontains=query)
        ).distinct()
    prefix = "-" if direction == "desc" else ""
    order_by = [f"{prefix}{field}" for field in sort_fields[sort]]
    if sort != "title":
        order_by.append("title")
    books = Paginator(books.order_by(*order_by, "pk"), 50).get_page(request.GET.get("page"))
    for book in books:
        book.cover_fetch_eligible = not book.cover_image and is_valid_isbn(book.isbn13 or book.isbn10)
    sort_headers = [
        {
            "key": key,
            "label": label,
            "active": sort == key,
            "direction": direction if sort == key else "",
            "next_direction": "desc" if sort == key and direction == "asc" else "asc",
        }
        for key, label in (
            ("title", "Titre"),
            ("author", "Auteur(s)"),
            ("isbn", "ISBN"),
            ("availability", "Disponibilité"),
            ("copies", "Exemplaires"),
            ("cover", "Couverture"),
            ("catalog_status", "Fiche"),
        )
    ]
    return render(
        request,
        "library/book_list.html",
        {"books": books, "query": query, "sort": sort, "direction": direction, "sort_headers": sort_headers, "show_archived": show_archived},
    )


@staff_member_required(login_url="staff_login")
@require_POST
def fetch_book_covers(request):
    form = FetchCoversForm(request.POST)
    next_url = request.POST.get("next", "")
    redirect_to = next_url if url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ) else reverse("book_list")
    if not form.is_valid():
        messages.error(request, "Sélectionnez au moins un livre sans couverture.")
        return redirect(redirect_to)

    counts = {"downloaded": 0, "unavailable": 0, "without_isbn": 0, "existing": 0, "failed": 0}
    for book in form.cleaned_data["books"].order_by("title"):
        if book.cover_image:
            counts["existing"] += 1
            continue
        isbn = book.isbn13 or book.isbn10
        if not is_valid_isbn(isbn):
            counts["without_isbn"] += 1
            continue
        try:
            downloaded = download_cover_by_isbn(isbn)
            if not downloaded:
                counts["unavailable"] += 1
                continue
            content, extension = downloaded
            book.cover_image.save(f"{clean_isbn(isbn)}.{extension}", ContentFile(content), save=False)
            book.save(update_fields=["cover_image", "updated_at"])
            counts["downloaded"] += 1
        except Exception:
            logger.exception("Could not fetch a cover for book %s", book.pk)
            counts["failed"] += 1

    summary = [
        f'{counts["downloaded"]} téléchargée(s)',
        f'{counts["unavailable"]} introuvable(s)',
        f'{counts["without_isbn"]} sans ISBN valide',
        f'{counts["existing"]} déjà présente(s)',
    ]
    if counts["failed"]:
        summary.append(f'{counts["failed"]} en échec')
    messages.success(request, f'Recherche des couvertures terminée : {", ".join(summary)}.')
    return redirect(redirect_to)


@staff_member_required(login_url="staff_login")
def book_detail(request, pk):
    book = get_object_or_404(Book, pk=pk)
    copy_sort = request.GET.get("sort", "copy")
    copy_direction = request.GET.get("direction", "asc")
    copy_sort_fields = {
        "copy": ("copy_number",),
        "status": ("status",),
        "shelf": ("shelf_location",),
        "condition": ("condition",),
    }
    if copy_sort not in copy_sort_fields:
        copy_sort = "copy"
    if copy_direction not in {"asc", "desc"}:
        copy_direction = "asc"
    loans = Loan.objects.filter(copy__book=book).select_related("copy", "borrower")[:20]
    prefix = "-" if copy_direction == "desc" else ""
    copy_order = [f"{prefix}{field}" for field in copy_sort_fields[copy_sort]]
    if copy_sort != "copy":
        copy_order.append("copy_number")
    copies = list(book.copies.order_by(*copy_order))
    active_copy_ids = set(Loan.objects.filter(copy__book=book, return_date__isnull=True).values_list("copy_id", flat=True))
    for copy in copies:
        copy.has_active_loan = copy.id in active_copy_ids
    return render(
        request,
        "library/book_detail.html",
        {
            "book": book,
            "copies": copies,
            "loans": loans,
            "has_active_loans": bool(active_copy_ids),
            "has_multiple_copies": len(copies) > 1,
            "sort_headers": [
                {
                    "key": key,
                    "label": label,
                    "active": copy_sort == key,
                    "direction": copy_direction if copy_sort == key else "",
                    "next_direction": "desc" if copy_sort == key and copy_direction == "asc" else "asc",
                }
                for key, label in (("copy", "Exemplaire"), ("status", "Statut"), ("shelf", "Étagère"), ("condition", "État"))
            ],
        },
    )


def _archive_copy(copy, today):
    """Remove a copy from the catalogue; a borrowed copy stays on loan and is archived when returned."""
    copy.archived_on = copy.archived_on or today
    if not copy.loans.filter(return_date__isnull=True).exists():
        copy.status = Copy.Status.ARCHIVED
    copy.save(update_fields=["archived_on", "status"])


def _confirm_removal(request, target, active_loans):
    return render(request, "library/remove_confirm.html", {"target": target, "active_loans": active_loans})


@staff_member_required(login_url="staff_login")
@require_POST
def delete_book(request, pk):
    """Retire un livre du catalogue sans rien effacer ; un livre emprunté demande une confirmation."""
    with transaction.atomic():
        book = get_object_or_404(Book.objects.select_for_update(), pk=pk)
        active_loans = Loan.objects.filter(copy__book=book, return_date__isnull=True).select_related("copy", "borrower")
        if active_loans.exists() and request.POST.get("confirm_borrowed") != "1":
            return _confirm_removal(request, book, active_loans)
        today = timezone.localdate()
        book.archived_on = today
        book.save(update_fields=["archived_on"])
        for copy in book.copies.select_for_update():
            _archive_copy(copy, today)
    messages.success(request, f"« {book.title} » est retiré du catalogue. Son historique d'emprunts est conservé.")
    return redirect(book)


@staff_member_required(login_url="staff_login")
@require_POST
def restore_book(request, pk):
    with transaction.atomic():
        book = get_object_or_404(Book.objects.select_for_update(), pk=pk)
        book.archived_on = None
        book.save(update_fields=["archived_on"])
        for copy in book.copies.select_for_update().filter(archived_on__isnull=False):
            copy.archived_on = None
            if copy.status == Copy.Status.ARCHIVED:
                copy.status = Copy.Status.AVAILABLE
            copy.save(update_fields=["archived_on", "status"])
    messages.success(request, f"« {book.title} » est de retour dans le catalogue.")
    return redirect(book)


@staff_member_required(login_url="staff_login")
@require_POST
def delete_book_photo(request, pk):
    book = get_object_or_404(Book, pk=pk)
    if book.cover_image:
        book.cover_image.delete(save=False)
        book.cover_image = ""
        book.save(update_fields=["cover_image", "updated_at"])
        messages.success(request, "La photo enregistrée du livre a été supprimée.")
    return redirect(book)


@staff_member_required(login_url="staff_login")
@require_GET
def isbn_metadata(request):
    isbn = clean_isbn(request.GET.get("isbn"))
    if not is_valid_isbn(isbn):
        return JsonResponse({"error": "Ce n'est pas un ISBN-10 ou ISBN-13 valide."}, status=400)

    existing = Book.objects.filter(Q(isbn13=isbn) | Q(isbn10=isbn)).first()
    if existing:
        return JsonResponse(
            {
                "source": "catalog",
                "title": existing.title,
                "authors": existing.authors,
                "message": "Cet ISBN est déjà dans le catalogue. L'enregistrer ajoutera un autre exemplaire.",
            }
        )

    try:
        metadata = lookup_book_by_isbn(isbn)
    except MetadataLookupError:
        return JsonResponse({"error": "Les informations gratuites sur les ISBN sont momentanément indisponibles."}, status=503)
    if not metadata:
        return JsonResponse(
            {
                "source": "none",
                "title": "",
                "authors": "",
                "message": "Cet ISBN est valide, mais aucune information n'a été trouvée. Il sera enregistré ; saisissez le titre et l'auteur à la main.",
                "search_url": f"https://www.google.com/search?q={quote_plus(chr(34) + isbn + chr(34) + ' livre')}",
            }
        )
    return JsonResponse(
        {
            "source": "open_library",
            "title": metadata.get("title", ""),
            "subtitle": metadata.get("subtitle", ""),
            "authors": metadata.get("authors", ""),
            "publisher": metadata.get("publisher", ""),
            "publication_year": metadata.get("publication_year"),
            "language": metadata.get("language", ""),
            "description": metadata.get("description", ""),
            "cover_url": metadata.get("cover_url", ""),
            "message": "Informations du livre remplies depuis le catalogue gratuit Open Library.",
        }
    )


@staff_member_required(login_url="staff_login")
def book_create(request):
    if request.method == "POST":
        form = BookForm(request.POST, request.FILES)
        if form.is_valid():
            book = form.save(commit=False)
            isbn = book.isbn13 or book.isbn10
            book.needs_information = book.needs_information or not (isbn and book.authors and book.language)
            if not book.cover_image:
                _attach_intake_cover(book, isbn, None)
            book.save()
            Copy.objects.create(
                book=book,
                copy_number=1,
                shelf_location=form.cleaned_data.get("first_copy_shelf", ""),
                condition=form.cleaned_data.get("first_copy_condition") or Copy.Condition.GOOD,
            )
            messages.success(request, "Livre et premier exemplaire ajoutés.")
            return redirect(book)
    else:
        form = BookForm(initial={"first_copy_condition": Copy.Condition.GOOD})
    return render(request, "library/book_form.html", {"form": form, "title": "Ajouter un livre", "is_edit": False})


@staff_member_required(login_url="staff_login")
def book_edit(request, pk):
    book = get_object_or_404(Book, pk=pk)
    if request.method == "POST":
        form = BookEditForm(request.POST, request.FILES, instance=book)
        if form.is_valid():
            book = form.save()
            messages.success(request, "Informations du livre mises à jour.")
            return redirect(book)
    else:
        form = BookEditForm(instance=book)
    return render(request, "library/book_form.html", {"form": form, "title": "Modifier le livre", "is_edit": True})


@staff_member_required(login_url="staff_login")
def photo_intake(request):
    if request.method == "POST":
        form = PhotoIntakeForm(request.POST, request.FILES)
        if form.is_valid():
            photo = form.cleaned_data["photos"]
            isbn = clean_isbn(form.cleaned_data.get("isbn")) or decode_isbn_from_image(photo)
            existing_book = None
            if isbn:
                existing_book = Book.objects.filter(Q(isbn13=isbn) | Q(isbn10=isbn)).first()

            if existing_book is not None:
                if not existing_book.cover_image:
                    _attach_intake_cover(existing_book, isbn, photo)
                    existing_book.save(update_fields=["cover_image", "updated_at"])
                copy = Copy.objects.create(
                    book=existing_book,
                    copy_number=_next_copy_number(existing_book),
                    shelf_location=form.cleaned_data.get("shelf_location", ""),
                    condition=form.cleaned_data.get("condition") or Copy.Condition.GOOD,
                )
                messages.success(request, f"Exemplaire n°{copy.copy_number} ajouté au livre existant. Imprimez son étiquette QR avant de le ranger.")
                return redirect(copy)

            metadata = {}
            if isbn:
                try:
                    metadata = lookup_book_by_isbn(isbn)
                except MetadataLookupError:
                    messages.warning(request, "Le livre a été enregistré, mais la recherche gratuite d'informations par ISBN est indisponible.")

            if not isbn and not form.cleaned_data.get("title"):
                form.add_error(None, "Aucun code-barres ISBN n'a été détecté. Saisissez l'ISBN ou le titre, ou reprenez une photo du code-barres de plus près.")
                return render(request, "library/photo_intake.html", {"form": form})

            title = form.cleaned_data.get("title") or metadata.get("title") or f"ISBN {isbn}"
            authors = form.cleaned_data.get("authors") or metadata.get("authors", "")
            book = Book(
                title=title,
                subtitle=metadata.get("subtitle", ""),
                authors=authors,
                isbn10=metadata.get("isbn10") or (isbn if len(isbn) == 10 else ""),
                isbn13=metadata.get("isbn13") or (isbn if len(isbn) == 13 else ""),
                publisher=metadata.get("publisher", ""),
                publication_year=metadata.get("publication_year"),
                language=metadata.get("language", ""),
                description=metadata.get("description", ""),
                needs_information=not (isbn and authors and metadata.get("language")),
            )
            _attach_intake_cover(book, isbn, photo)
            book.save()
            copy = Copy.objects.create(
                book=book,
                copy_number=1,
                shelf_location=form.cleaned_data.get("shelf_location", ""),
                condition=form.cleaned_data.get("condition") or Copy.Condition.GOOD,
            )
            messages.success(request, "Un exemplaire a été créé à partir de la photo. Imprimez son étiquette QR avant de le ranger.")
            return redirect(copy)
    else:
        form = PhotoIntakeForm()
    return render(request, "library/photo_intake.html", {"form": form})


@staff_member_required(login_url="staff_login")
def add_copy(request, book_pk):
    book = get_object_or_404(Book, pk=book_pk)
    if request.method == "POST":
        form = CopyForm(request.POST)
        if form.is_valid():
            copy = form.save(commit=False)
            copy.book = book
            copy.copy_number = _next_copy_number(book)
            copy.save()
            messages.success(request, "Exemplaire ajouté.")
            return redirect(copy)
    else:
        form = CopyForm(initial={"condition": Copy.Condition.GOOD, "status": Copy.Status.AVAILABLE})
    return render(request, "library/copy_form.html", {"form": form, "book": book})


@staff_member_required(login_url="staff_login")
def copy_edit(request, pk):
    copy = get_object_or_404(Copy.objects.select_related("book"), pk=pk)
    if request.method == "POST":
        form = CopyEditForm(request.POST, instance=copy)
        if form.is_valid():
            copy = form.save()
            messages.success(request, "Informations de l'exemplaire mises à jour.")
            return redirect(copy)
    else:
        form = CopyEditForm(instance=copy)
    return render(request, "library/copy_form.html", {"form": form, "book": copy.book, "copy": copy, "is_edit": True})


@staff_member_required(login_url="staff_login")
def copy_detail(request, pk):
    copy = get_object_or_404(Copy.objects.select_related("book"), pk=pk)
    loans = copy.loans.select_related("borrower").all()[:20]
    active_loan = copy.active_loan
    return render(
        request,
        "library/copy_detail.html",
        {
            "copy": copy,
            "loans": loans,
            "active_loan": active_loan,
            "has_multiple_copies": copy.book.copies.count() > 1,
        },
    )


@staff_member_required(login_url="staff_login")
def correct_loan_borrower(request, pk):
    loan = get_object_or_404(
        Loan.objects.select_related("copy__book", "borrower__school_class"),
        pk=pk,
        return_date__isnull=True,
    )
    if request.method == "POST":
        form = LoanBorrowerCorrectionForm(request.POST, loan=loan)
        if form.is_valid():
            with transaction.atomic():
                locked_loan = get_object_or_404(
                    Loan.objects.select_for_update().select_related("copy__book", "borrower__school_class"),
                    pk=loan.pk,
                    return_date__isnull=True,
                )
                new_borrower = form.cleaned_data["borrower"]
                if locked_loan.borrower_id == new_borrower.id:
                    form.add_error("borrower", "Choisissez un autre emprunteur.")
                else:
                    previous_name = locked_loan.borrower.full_name
                    locked_loan.borrower = new_borrower
                    locked_loan.school_class_id = new_borrower.school_class_id
                    locked_loan.save(update_fields=["borrower", "school_class"])
                    messages.success(
                        request,
                        f"Emprunteur de « {locked_loan.copy.book.title} » modifié : {previous_name} remplacé par {new_borrower.full_name}.",
                    )
                    return redirect(locked_loan.copy)
    else:
        form = LoanBorrowerCorrectionForm(loan=loan)
    return render(request, "library/loan_borrower_form.html", {"form": form, "loan": loan})


@staff_member_required(login_url="staff_login")
@require_POST
def delete_copy(request, pk):
    """Retire un exemplaire du catalogue sans effacer son historique."""
    with transaction.atomic():
        copy = get_object_or_404(Copy.objects.select_for_update().select_related("book"), pk=pk)
        active_loans = copy.loans.filter(return_date__isnull=True).select_related("copy", "borrower")
        if active_loans.exists() and request.POST.get("confirm_borrowed") != "1":
            return _confirm_removal(request, copy, active_loans)
        _archive_copy(copy, timezone.localdate())
    messages.success(request, f"L'exemplaire n°{copy.copy_number} de « {copy.book.title} » est retiré. Son historique est conservé.")
    return redirect(copy.book)


@staff_member_required(login_url="staff_login")
def borrower_list(request):
    people = Borrower.objects.all()
    query = request.GET.get("q", "").strip()
    sort = request.GET.get("sort", "borrower")
    direction = request.GET.get("direction", "asc")
    sort_fields = {
        "borrower": ("last_name", "first_name"),
        "class": ("display_group",),
        "loans": ("active_loan_count",),
        "status": ("active",),
    }
    if sort not in sort_fields:
        sort = "borrower"
    if direction not in {"asc", "desc"}:
        direction = "asc"
    borrowers = people.annotate(
        active_loan_count=Count("loans", filter=Q(loans__return_date__isnull=True)),
        overdue_loan_count=Count(
            "loans",
            filter=Q(loans__return_date__isnull=True, loans__due_date__lt=timezone.localdate()),
        ),
    )
    borrowers = borrowers.select_related("position", "school_class").annotate(
        display_group=Coalesce(NullIf("position__name", Value("")), NullIf("school_class__name", Value("")))
    )
    if query:
        borrowers = borrowers.filter(
            Q(borrower_id__icontains=query)
            | Q(school_id__icontains=query)
            | Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(school_class__name__icontains=query)
            | Q(email__icontains=query)
            | Q(position__name__icontains=query)
        )
    prefix = "-" if direction == "desc" else ""
    order_by = [f"{prefix}{field}" for field in sort_fields[sort]]
    if sort != "borrower":
        order_by.extend(["last_name", "first_name"])
    if sort == "class":
        order_by[0] = F("display_group").desc(nulls_last=True) if direction == "desc" else F("display_group").asc(nulls_last=True)
    borrowers = borrowers.order_by(*order_by)
    sort_headers = [
        {
            "key": key,
            "label": label,
            "active": sort == key,
            "direction": direction if sort == key else "",
            "next_direction": "desc" if sort == key and direction == "asc" else "asc",
        }
        for key, label in (
            ("borrower", "Emprunteur"),
            ("class", "Classe / Fonction"),
            ("loans", "Emprunts en cours"),
            ("status", "Statut"),
        )
    ]
    return render(
        request,
        "library/borrower_list.html",
        {
            "borrowers": borrowers,
            "query": query,
            "sort": sort,
            "direction": direction,
            "sort_headers": sort_headers,
            "total_borrowers": people.count(),
            "active_borrowers": people.filter(active=True).count(),
            "borrowers_with_loans": people.filter(loans__isnull=False, loans__return_date__isnull=True).distinct().count(),
        },
    )


@staff_member_required(login_url="staff_login")
def borrower_detail(request, pk):
    borrower = get_object_or_404(Borrower, pk=pk)
    active_loans = borrower.loans.filter(return_date__isnull=True).select_related("copy__book")
    loan_history = borrower.loans.select_related("copy__book")[:30]
    return render(
        request,
        "library/borrower_detail.html",
        {
            "borrower": borrower,
            "active_loans": active_loans,
            "loan_history": loan_history,
            "active_loan_count": active_loans.count(),
            "overdue_loan_count": active_loans.filter(due_date__lt=timezone.localdate()).count(),
        },
    )


@staff_member_required(login_url="staff_login")
def borrower_create(request):
    if request.method == "POST":
        form = BorrowerForm(request.POST)
        if form.is_valid():
            borrower = form.save()
            messages.success(request, "Emprunteur ajouté.")
            return redirect(borrower)
    else:
        form = BorrowerForm(initial={"active": True, "school_role": Borrower.SchoolRole.STUDENT})
    return render(request, "library/borrower_form.html", {"form": form, "title": "Ajouter un emprunteur"})


@staff_member_required(login_url="staff_login")
def borrower_edit(request, pk):
    borrower = get_object_or_404(Borrower, pk=pk)
    if request.method == "POST":
        form = BorrowerForm(request.POST, instance=borrower)
        if form.is_valid():
            borrower = form.save()
            messages.success(request, "Informations de l'emprunteur mises à jour.")
            return redirect(borrower)
    else:
        form = BorrowerForm(instance=borrower)
    return render(request, "library/borrower_form.html", {"form": form, "title": "Modifier l'emprunteur"})


@require_GET
def circulation_borrower_search(request):
    query = request.GET.get("q", "").strip()
    action = request.GET.get("action", PhotoCirculationForm.Action.CHECKOUT)
    if len(query) < 2 or action not in PhotoCirculationForm.Action.values:
        return JsonResponse({"results": []})

    borrowers = Borrower.objects.select_related("school_class")
    if action == PhotoCirculationForm.Action.CHECKOUT:
        borrowers = borrowers.filter(active=True)
    else:
        borrowers = borrowers.filter(loans__return_date__isnull=True)
    borrowers = (
        borrowers.filter(
            Q(borrower_id__icontains=query)
            | Q(school_id__icontains=query)
            | Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
        )
        .distinct()
        .order_by("last_name", "first_name")[:8]
    )
    return JsonResponse(
        {
            "results": [
                {
                    "id": str(borrower.id),
                    "name": borrower.full_name,
                    "identifier": borrower.borrower_id,
                    "class_name": str(borrower.school_class or ""),
                }
                for borrower in borrowers
            ]
        }
    )


@require_GET
def circulation_borrower_loans(request, pk):
    loans = Loan.objects.filter(
        borrower_id=pk,
        return_date__isnull=True,
    ).select_related("copy__book").order_by("copy__book__title", "copy__copy_number")
    return JsonResponse(
        {
            "loans": [
                {
                    "copy_id": str(loan.copy_id),
                    "title": loan.copy.book.title,
                    "copy_number": loan.copy.copy_number,
                    "due_date": loan.due_date.isoformat(),
                    "overdue": loan.is_overdue,
                    "cover_url": loan.copy.book.cover_image.url if loan.copy.book.cover_image else "",
                }
                for loan in loans
            ]
        }
    )


def photo_circulation(request):
    if request.method == "POST":
        confirmation_token = request.POST.get("confirmation_token")
        intent = request.POST.get("intent", "confirm")
        if confirmation_token and intent == "add_another":
            try:
                payload = _circulation_payload(confirmation_token)
                if payload["action"] != PhotoCirculationForm.Action.CHECKOUT:
                    raise ValueError("Seul un prêt permet d'ajouter un autre livre.")
                borrower = Borrower.objects.get(pk=payload["borrower_id"], active=True)
                if len(payload["copy_ids"]) >= MAX_CHECKOUT_BOOKS:
                    raise ValueError(f"Un prêt peut contenir au maximum {MAX_CHECKOUT_BOOKS} livres.")
                form = PhotoCirculationForm(
                    initial={
                        "action": payload["action"],
                        "borrower": borrower.id,
                        "due_date": payload["due_date"],
                    }
                )
                return _checkout_scan(request, form, payload)
            except signing.BadSignature:
                messages.error(request, "Ce panier a expiré. Recommencez le prêt.")
            except (Borrower.DoesNotExist, KeyError, ValueError) as exc:
                messages.error(request, str(exc) or "Ce panier n'est plus valide.")
            return redirect("photo_circulation")

        remove_copy_id = request.POST.get("remove_copy_id")
        if confirmation_token and remove_copy_id:
            try:
                payload = _circulation_payload(confirmation_token)
                if payload["action"] != PhotoCirculationForm.Action.CHECKOUT:
                    raise ValueError("On ne peut retirer des livres que d'un panier de prêt.")
                borrower = Borrower.objects.get(pk=payload["borrower_id"], active=True)
                if remove_copy_id not in payload["copy_ids"]:
                    raise ValueError("Ce livre n'est pas dans ce panier.")
                payload["copy_ids"] = [copy_id for copy_id in payload["copy_ids"] if copy_id != remove_copy_id]
                if not payload["copy_ids"]:
                    messages.info(request, "Le panier est vide.")
                    next_url = reverse("photo_circulation")
                    return redirect(f"{next_url}?borrower={borrower.id}&action={payload['action']}")
                form = PhotoCirculationForm(
                    initial={
                        "action": payload["action"],
                        "borrower": borrower.id,
                        "due_date": payload["due_date"],
                    }
                )
                return _checkout_confirmation(request, form, payload)
            except signing.BadSignature:
                messages.error(request, "Ce panier a expiré. Recommencez le prêt.")
            except (Borrower.DoesNotExist, KeyError, ValueError) as exc:
                messages.error(request, str(exc) or "Ce panier n'est plus valide.")
            return redirect("photo_circulation")

        if confirmation_token:
            try:
                payload = _circulation_payload(confirmation_token)
                action = payload["action"]
                borrower = Borrower.objects.get(pk=payload["borrower_id"])
                if action == PhotoCirculationForm.Action.CHECKOUT and not borrower.active:
                    raise ValueError("Cet emprunteur n'est plus actif.")
                due_date = payload.get("due_date") or None
                with transaction.atomic():
                    copies = _ordered_copies(payload["copy_ids"], lock=True)
                    for selected_copy in copies:
                        _perform_circulation(selected_copy, borrower, action, due_date)
                    if action == PhotoCirculationForm.Action.CHECKOUT:
                        if len(copies) == 1:
                            success_message = f"{copies[0].book.title} prêté à {borrower.full_name}."
                        else:
                            success_message = f"{len(copies)} livres prêtés à {borrower.full_name}."
                    else:
                        success_message = f"{len(copies)} livre{'s' if len(copies) > 1 else ''} rendu{'s' if len(copies) > 1 else ''} par {borrower.full_name}."
            except signing.BadSignature:
                messages.error(request, "Cette confirmation a expiré. Scannez à nouveau le livre.")
                return redirect("photo_circulation")
            except (Borrower.DoesNotExist, Copy.DoesNotExist, KeyError, ValueError) as exc:
                messages.error(request, str(exc) or "L'emprunt a changé. Scannez à nouveau le livre.")
                return redirect("photo_circulation")
            messages.success(request, success_message)
            request.session["circulation_receipt"] = {
                "borrower": borrower.full_name,
                "borrower_id": str(borrower.id),
                "action": action,
                "due_date": str(due_date or ""),
                "books": [
                    {"title": item.book.title, "copy_number": item.copy_number,
                     "cover": item.book.cover_image.url if item.book.cover_image else ""}
                    for item in copies
                ],
            }
            next_url = reverse("photo_circulation")
            return redirect(f"{next_url}?receipt=1")

        form = PhotoCirculationForm(request.POST, request.FILES)
        if form.is_valid():
            action = form.cleaned_data["action"]
            borrower = form.cleaned_data["borrower"]
            return_copies = list(form.cleaned_data.get("return_copies") or [])
            if action == PhotoCirculationForm.Action.CHECKIN and return_copies:
                for selected_copy in return_copies:
                    loan = selected_copy.active_loan
                    if loan is None or loan.borrower_id != borrower.id:
                        form.add_error("return_copies", "L'un de ces livres n'est pas emprunté par l'emprunteur sélectionné.")
                        return render(request, "library/photo_circulation.html", _circulation_context(form))
                token = signing.dumps(
                    {
                        "copy_ids": [str(selected_copy.id) for selected_copy in return_copies],
                        "borrower_id": str(borrower.id),
                        "action": action,
                        "due_date": "",
                    },
                    salt=CIRCULATION_SALT,
                )
                return render(
                    request,
                    "library/photo_circulation.html",
                    _circulation_context(
                        form,
                        confirmation=True,
                        confirmation_token=token,
                        copies=return_copies,
                        borrower=borrower,
                        action=action,
                    ),
                )
            basket_payload = None
            basket_token = form.cleaned_data.get("basket_token")
            if action == PhotoCirculationForm.Action.CHECKOUT and basket_token:
                try:
                    basket_payload = _circulation_payload(basket_token)
                    if basket_payload["action"] != action or basket_payload["borrower_id"] != str(borrower.id):
                        raise ValueError("Ce panier appartient à une autre opération.")
                    if len(basket_payload["copy_ids"]) >= MAX_CHECKOUT_BOOKS:
                        raise ValueError(f"Un prêt peut contenir au maximum {MAX_CHECKOUT_BOOKS} livres.")
                except signing.BadSignature:
                    form.add_error(None, "Ce panier a expiré. Recommencez le prêt.")
                    return render(request, "library/photo_circulation.html", _circulation_context(form))
                except (KeyError, ValueError) as exc:
                    form.add_error(None, str(exc))
                    return render(request, "library/photo_circulation.html", _circulation_context(form))

            copy = form.cleaned_data.get("manual_copy")
            if copy is None:
                try:
                    copy = _copy_from_photo(form.cleaned_data["book_photo"], action)
                except ValueError as exc:
                    form.add_error("book_photo", str(exc))
                    if basket_payload:
                        return _checkout_scan(request, form, basket_payload)
                    return render(request, "library/photo_circulation.html", _circulation_context(form))

            if action == PhotoCirculationForm.Action.CHECKOUT and copy.status != Copy.Status.AVAILABLE:
                form.add_error("book_photo", "Cet exemplaire n'est pas disponible pour un prêt.")
                if basket_payload:
                    return _checkout_scan(request, form, basket_payload)
                return render(request, "library/photo_circulation.html", _circulation_context(form))
            loan = copy.active_loan
            if action == PhotoCirculationForm.Action.CHECKIN:
                if loan is None:
                    form.add_error("book_photo", "Cet exemplaire n'a pas d'emprunt en cours à rendre.")
                    return render(request, "library/photo_circulation.html", _circulation_context(form))
                if loan.borrower_id != borrower.id:
                    form.add_error("borrower", "Cet exemplaire est emprunté par un autre emprunteur.")
                    return render(request, "library/photo_circulation.html", _circulation_context(form))

            due_date = form.cleaned_data.get("due_date") or default_form_due_date()
            if action == PhotoCirculationForm.Action.CHECKOUT:
                copy_ids = list(basket_payload["copy_ids"]) if basket_payload else []
                if str(copy.id) in copy_ids:
                    form.add_error("manual_copy" if form.cleaned_data.get("manual_copy") else "book_photo", "Ce livre est déjà dans le panier.")
                    return _checkout_scan(request, form, basket_payload)
                copy_ids.append(str(copy.id))
                payload = {
                    "copy_ids": copy_ids,
                    "borrower_id": str(borrower.id),
                    "action": action,
                    "due_date": basket_payload["due_date"] if basket_payload else due_date.isoformat(),
                }
                return _checkout_confirmation(request, form, payload)

            token = signing.dumps(
                {
                    "copy_ids": [str(copy.id)],
                    "borrower_id": str(borrower.id),
                    "action": action,
                    "due_date": "",
                },
                salt=CIRCULATION_SALT,
            )
            return render(
                request,
                "library/photo_circulation.html",
                _circulation_context(
                    form,
                    confirmation=True,
                    confirmation_token=token,
                    copy=copy,
                    borrower=borrower,
                    action=action,
                    due_date=due_date,
                ),
            )
    else:
        receipt = request.session.pop("circulation_receipt", None)
        if receipt and request.GET.get("receipt") == "1":
            return render(request, "library/photo_circulation.html", {"receipt": receipt})
        form = PhotoCirculationForm(
            initial={
                "borrower": request.GET.get("borrower", ""),
                "action": request.GET.get("action", PhotoCirculationForm.Action.CHECKOUT),
            }
        )
    return render(request, "library/photo_circulation.html", _circulation_context(form))


@staff_member_required(login_url="staff_login")
def checkout(request):
    form = CheckoutForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            borrower_id = _uuid_from_code(form.cleaned_data["borrower_code"], "BORROWER")
            copy_id = _uuid_from_code(form.cleaned_data["copy_code"], "COPY")
            with transaction.atomic():
                borrower = get_object_or_404(Borrower, pk=borrower_id, active=True)
                copy = get_object_or_404(Copy.objects.select_for_update().select_related("book"), pk=copy_id)
                message = _perform_circulation(
                    copy, borrower, PhotoCirculationForm.Action.CHECKOUT, form.cleaned_data["due_date"]
                )
        except ValueError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, message)
            return redirect("dashboard")
    return render(request, "library/checkout.html", {"form": form})


@staff_member_required(login_url="staff_login")
def return_copy(request):
    form = ReturnForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            copy_id = _uuid_from_code(form.cleaned_data["copy_code"], "COPY")
            with transaction.atomic():
                copy = get_object_or_404(Copy.objects.select_for_update().select_related("book"), pk=copy_id)
                loan = copy.active_loan
                if loan is None:
                    raise ValueError("Cet exemplaire n'a pas d'emprunt en cours.")
                _perform_circulation(copy, loan.borrower, PhotoCirculationForm.Action.CHECKIN)
        except ValueError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f"{copy.book.title} rendu.")
            return redirect(copy)
    return render(request, "library/return.html", {"form": form})


@staff_member_required(login_url="staff_login")
def label(request, kind, pk):
    if kind == "copy":
        obj = get_object_or_404(Copy.objects.select_related("book"), pk=pk)
        title = f"{obj.book.title} n°{obj.copy_number}"
        payload = obj.qr_code
    elif kind == "borrower":
        obj = get_object_or_404(Borrower, pk=pk)
        title = obj.full_name
        payload = obj.qr_code
    else:
        raise Http404("Type d'étiquette inconnu")
    return render(request, "library/label.html", {"title": title, "payload": payload, "qr_svg": mark_safe(svg_qr(payload))})


@staff_member_required(login_url="staff_login")
def import_books(request):
    if request.method == "POST":
        form = CsvImportForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                wrapper = TextIOWrapper(form.cleaned_data["csv_file"].file, encoding="utf-8-sig")
                reader = csv.DictReader(wrapper)
                if not reader.fieldnames or "Title" not in reader.fieldnames:
                    raise ValueError("Le CSV doit contenir une colonne Title.")
                result = import_catalog_rows(reader)
            except (UnicodeDecodeError, csv.Error, ValueError) as exc:
                form.add_error("csv_file", str(exc))
            else:
                physical_label = "livre physique" if result.copies_created == 1 else "livres physiques"
                title_label = "titre" if result.titles_created == 1 else "titres"
                messages.success(
                    request,
                    f"Import du catalogue terminé : {result.copies_created} {physical_label}, "
                    f"{result.titles_created} {title_label} créé(s), {result.titles_matched} exemplaire(s) ajouté(s) à un titre existant, "
                    f"{result.placeholder_titles} titre(s) non identifié(s), {result.existing_rows_skipped} ligne(s) déjà présente(s) ignorée(s).",
                )
                return redirect("book_list")
    else:
        form = CsvImportForm()
    return render(request, "library/import_books.html", {"form": form, **csv_columns("books")})


@staff_member_required(login_url="staff_login")
@require_GET
def download_csv_template(request, kind):
    if kind not in {"books", "borrowers"}:
        raise Http404("Modèle d'import inconnu.")
    output = StringIO()
    csv.writer(output).writerow(csv_columns(kind)["headers"])
    response = HttpResponse("\ufeff" + output.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="shelf-school-{kind}-template.csv"'
    return response


@staff_member_required(login_url="staff_login")
def export_books_csv(request):
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Source photo", "Photo position", "Title", "Subtitle", "Contributors", "ISBN", "Publisher",
            "Publication year", "Language", "Pages", "Format", "Category", "Topics", "Description",
            "Suggested Montessori level", "Suggested age range", "Suggested reading level",
            "Identification confidence", "Review notes", "Bibliographic source URL",
        ]
    )
    for copy in Copy.objects.select_related("book").order_by("book__title", "copy_number"):
        book = copy.book
        writer.writerow(
            [
                copy.source_photo, copy.source_position, book.title, book.subtitle, book.authors,
                book.isbn13 or book.isbn10, book.publisher, book.publication_year or "", book.language,
                book.page_count or "", book.format, book.category, book.topics, book.description,
                book.montessori_levels, book.suggested_age_range, book.suggested_reading_level,
                book.identification_confidence, book.review_notes, book.bibliographic_source_url,
            ]
        )
    response = HttpResponse(output.getvalue(), content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="library-books.csv"'
    return response


@staff_member_required(login_url="staff_login")
def backup_sqlite(request):
    database = settings.DATABASES["default"]
    if database["ENGINE"] != "django.db.backends.sqlite3":
        raise Http404("La sauvegarde SQLite n'est disponible qu'avec SQLite.")
    snapshot = tempfile.TemporaryFile()
    try:
        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/snapshot.sqlite3"
            with closing(sqlite3.connect(database["NAME"])) as source, closing(sqlite3.connect(path)) as destination:
                source.backup(destination)
            with open(path, "rb") as saved:
                shutil.copyfileobj(saved, snapshot)
        snapshot.seek(0)
        return FileResponse(snapshot, as_attachment=True, filename="library-db.sqlite3")
    except Exception:
        snapshot.close()
        raise


@staff_member_required(login_url="staff_login")
def employee_positions(request, pk=None):
    position = get_object_or_404(EmployeePosition, pk=pk) if pk else None
    if request.method == "POST" and request.POST.get("action") == "delete" and position:
        try:
            position.delete()
        except ProtectedError:
            messages.error(request, "Cette fonction est attribuée à du personnel. Désactivez-la plutôt.")
        else:
            messages.success(request, "Fonction supprimée.")
        return redirect("employee_positions")
    form = EmployeePositionForm(request.POST if request.method == "POST" else None, instance=position)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Fonction enregistrée.")
        return redirect("employee_positions")
    sort = request.GET.get("sort", "name")
    if sort not in {"name", "active", "assigned"}:
        sort = "name"
    return render(request, "library/employee_positions.html", {
        "form": form, "position": position,
        "positions": EmployeePosition.objects.annotate(assigned=Count("borrowers")).order_by(sort, "pk"),
    })


@staff_member_required(login_url="staff_login")
def school_classes(request, pk=None):
    school_class = get_object_or_404(SchoolClass, pk=pk) if pk else None
    if request.method == "POST" and request.POST.get("action") == "delete" and school_class:
        try:
            school_class.delete()
        except ProtectedError:
            messages.error(request, "Cette classe est attribuée à des élèves. Désactivez-la plutôt.")
        else:
            messages.success(request, "Classe supprimée.")
        return redirect("school_classes")
    form = SchoolClassForm(request.POST if request.method == "POST" else None, instance=school_class)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Classe enregistrée.")
        return redirect("school_classes")
    sort = request.GET.get("sort", "name")
    if sort not in {"name", "active", "assigned"}:
        sort = "name"
    return render(request, "library/school_classes.html", {
        "form": form, "school_class": school_class,
        "classes": SchoolClass.objects.filter(school_year=SchoolYear.current()).annotate(assigned=Count("borrowers")).order_by(sort, "pk"),
    })


@staff_member_required(login_url="staff_login")
def my_account(request):
    preference = UserPreference.objects.filter(user=request.user).first() or UserPreference(user=request.user)
    appearance = UserPreferenceForm(instance=preference)
    workflow = UserWorkflowForm(instance=preference)
    password = PasswordChangeForm(request.user)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "appearance":
            appearance = UserPreferenceForm(request.POST, instance=preference)
            if appearance.is_valid():
                appearance.save()
                messages.success(request, "Apparence enregistrée.")
                return redirect("my_account")
        elif action == "workflow":
            workflow = UserWorkflowForm(request.POST, instance=preference)
            if workflow.is_valid():
                workflow.save()
                messages.success(request, "Préférences enregistrées.")
                return redirect("my_account")
        elif action == "password":
            password = PasswordChangeForm(request.user, request.POST)
            if password.is_valid():
                user = password.save()
                update_session_auth_hash(request, user)
                messages.success(request, "Mot de passe modifié.")
                return redirect("my_account")
        else:
            return HttpResponse("Action de compte inconnue.", status=400)
    password.fields["old_password"].widget.attrs.pop("autofocus", None)
    return render(request, "library/my_account.html", {"appearance_form": appearance, "workflow_form": workflow, "password_form": password})


@staff_member_required(login_url="staff_login")
def school_settings(request):
    profile = SchoolProfile.current()
    if request.method == "POST":
        form = SchoolProfileForm(request.POST, request.FILES, instance=profile)
        if form.is_valid():
            profile = form.save(commit=False)
            profile.setup_completed = True
            profile.save()
            messages.success(request, "Paramètres de l'école enregistrés.")
            return redirect("school_settings")
    else:
        form = SchoolProfileForm(instance=profile)
    return render(request, "library/school_settings.html", {"form": form})


@staff_member_required(login_url="staff_login")
def staff_account_list(request):
    _require_system_administrator(request)
    accounts = get_user_model().objects.filter(is_staff=True).order_by("username")
    return render(request, "library/staff_account_list.html", {"accounts": accounts})


@staff_member_required(login_url="staff_login")
def staff_account_create(request):
    _require_system_administrator(request)
    form = StaffAccountCreationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        existing_borrower = form.cleaned_data["borrower"]
        account = form.save()
        if existing_borrower:
            generated_profile = account.borrower_profile
            generated_profile.delete()
            existing_borrower.staff_account = account
            existing_borrower.save()
            messages.success(request, f"Compte du personnel {account.username} créé et associé à la fiche existante.")
        else:
            messages.success(request, f"Compte du personnel {account.username} et fiche d'emprunteur créés.")
        return redirect("staff_account_list")
    return render(request, "library/staff_account_form.html", {"form": form, "title": "Ajouter un compte du personnel"})


@staff_member_required(login_url="staff_login")
def staff_account_edit(request, pk):
    _require_system_administrator(request)
    account = get_object_or_404(get_user_model(), pk=pk, is_staff=True)
    form = StaffAccountEditForm(request.POST or None, instance=account, operator=request.user)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Compte du personnel {account.username} mis à jour.")
        return redirect("staff_account_list")
    return render(
        request,
        "library/staff_account_form.html",
        {"form": form, "title": "Modifier le compte du personnel", "account": account},
    )


@staff_member_required(login_url="staff_login")
def staff_account_password(request, pk):
    _require_system_administrator(request)
    account = get_object_or_404(get_user_model(), pk=pk, is_staff=True)
    form = SetPasswordForm(account, request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        if account == request.user:
            update_session_auth_hash(request, account)
        messages.success(request, f"Mot de passe de {account.username} mis à jour.")
        return redirect("staff_account_list")
    return render(
        request,
        "library/staff_account_form.html",
        {"form": form, "title": "Réinitialiser le mot de passe", "account": account, "is_password_form": True},
    )


@staff_member_required(login_url="staff_login")
def import_borrowers(request):
    form = BorrowerCsvImportForm(request.POST or None, request.FILES or None)
    preview = None
    if request.method == "POST":
        action = request.POST.get("action", "preview")
        try:
            if action == "confirm":
                stored = request.session.get("borrower_import_preview") or {}
                if stored.get("user_id") != request.user.pk or not stored.get("rows"):
                    raise ValueError("L'aperçu de l'import a expiré. Envoyez à nouveau le CSV.")
                result = import_borrower_rows(stored["rows"])
                request.session.pop("borrower_import_preview", None)
                messages.success(
                    request,
                    f"Élèves importés : {result.created} créé(s), "
                    f"{len(result.duplicates)} doublon(s) possible(s) non importé(s), {result.skipped} ligne(s) vide(s) ignorée(s).",
                )
                return redirect("borrower_list")
            if not form.is_valid():
                return render(request, "library/import_borrowers.html", {"form": form, "preview": preview, **csv_columns("borrowers")})
            wrapper = TextIOWrapper(form.cleaned_data["csv_file"].file, encoding="utf-8-sig")
            reader = csv.DictReader(wrapper)
            required = {"First name", "Last name"}
            if not required.issubset(set(reader.fieldnames or [])):
                raise ValueError("Le CSV doit contenir les colonnes First name et Last name.")
            rows = list(reader)
            preview = preview_borrower_rows(rows)
            request.session["borrower_import_preview"] = {"user_id": request.user.pk, "rows": rows}
        except (UnicodeDecodeError, csv.Error, ValueError) as exc:
            form.add_error("csv_file", str(exc))
    return render(request, "library/import_borrowers.html", {"form": form, "preview": preview, **csv_columns("borrowers")})

@staff_member_required(login_url="staff_login")
def overdue_loans(request):
    sort = request.GET.get("sort", "due")
    direction = request.GET.get("direction", "asc")
    sort_fields = {
        "due": ("due_date",),
        "book": ("copy__book__title",),
        "copy": ("copy__copy_number",),
        "borrower": ("borrower__last_name", "borrower__first_name"),
        "borrower_id": ("borrower__borrower_id",),
        "class": ("borrower__school_class__name",),
    }
    if sort not in sort_fields:
        sort = "due"
    if direction not in {"asc", "desc"}:
        direction = "asc"
    prefix = "-" if direction == "desc" else ""
    order_by = [f"{prefix}{field}" for field in sort_fields[sort]]
    if sort != "due":
        order_by.append("due_date")
    loans = Loan.objects.filter(
        return_date__isnull=True,
        due_date__lt=timezone.localdate(),
    ).select_related("copy__book", "borrower__school_class").order_by(*order_by)
    sort_headers = [
        {
            "key": key,
            "label": label,
            "active": sort == key,
            "direction": direction if sort == key else "",
            "next_direction": "desc" if sort == key and direction == "asc" else "asc",
        }
        for key, label in (
            ("due", "À rendre le"),
            ("book", "Livre"),
            ("copy", "Exemplaire"),
            ("borrower", "Emprunteur"),
            ("borrower_id", "N° d'emprunteur"),
            ("class", "Classe"),
        )
    ]
    return render(request, "library/overdue_loans.html", {"loans": loans, "sort_headers": sort_headers})


@staff_member_required(login_url="staff_login")
def overdue_loans_csv(request):
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["Livre", "Exemplaire", "N° d'emprunteur", "Emprunteur", "Classe", "Date d'emprunt", "Date de retour prévue"])
    loans = Loan.objects.filter(
        return_date__isnull=True,
        due_date__lt=timezone.localdate(),
    ).select_related("copy__book", "borrower__school_class").order_by("due_date")
    for loan in loans:
        writer.writerow(
            [
                loan.copy.book.title,
                loan.copy.copy_number,
                loan.borrower.borrower_id,
                loan.borrower.full_name,
                str(loan.borrower.school_class or ""),
                loan.checkout_date,
                loan.due_date,
            ]
        )
    response = HttpResponse(output.getvalue(), content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="overdue-loans.csv"'
    return response


SCHOOL_LEVELS = ["TPS", "PS", "MS", "GS", "CP", "CE1", "CE2", "CM1", "CM2"]


def _suggested_destination(old_class_name, new_class_names):
    """Suggest the next level's class (CP -> CE1...); CM2 pupils leave the school."""
    tokens = old_class_name.upper().replace("-", " ").replace("/", " ").split()
    levels = [token for token in tokens if token in SCHOOL_LEVELS]
    if not levels:
        return ""
    highest = max(SCHOOL_LEVELS.index(level) for level in levels)
    if highest == len(SCHOOL_LEVELS) - 1:
        return school_year_service.LEAVES_SCHOOL
    next_level = SCHOOL_LEVELS[highest + 1]
    for name in new_class_names:
        if next_level in name.upper().replace("-", " ").replace("/", " ").split():
            return name
    return ""


@staff_member_required(login_url="staff_login")
def school_year_overview(request):
    current = SchoolYear.current()
    years = SchoolYear.objects.annotate(class_count=Count("classes", distinct=True), loan_count=Count("loans", distinct=True))
    return render(request, "library/school_year_overview.html", {
        "current_year": current,
        "years": years,
        "open_loans": school_year_service.open_loans_from_previous_years(),
    })


@staff_member_required(login_url="staff_login")
def school_year_new(request):
    current = SchoolYear.current()
    name, start_date, end_date = school_year_service.next_year_defaults()
    class_names_text = "\n".join(SchoolClass.objects.filter(school_year=current, active=True).values_list("name", flat=True))
    step = request.POST.get("step") if request.method == "POST" else None
    error = None
    if step in {"classes", "confirm"}:
        name = request.POST.get("name", "").strip()
        class_names_text = request.POST.get("class_names", "")
        try:
            start_date = date.fromisoformat(request.POST.get("start_date", ""))
            end_date = date.fromisoformat(request.POST.get("end_date", ""))
        except ValueError:
            error = "Les dates doivent être au format AAAA-MM-JJ."
        class_names = school_year_service.parse_class_names(class_names_text)
        if not error and not class_names:
            error = "Ajoutez au moins une classe pour la nouvelle année."
        if not error and SchoolYear.objects.filter(name__iexact=name).exists():
            error = f"L'année {name} existe déjà."
        if not error and step == "confirm":
            placements = {key.removeprefix("placement_"): value for key, value in request.POST.items() if key.startswith("placement_")}
            try:
                new_year, summary = school_year_service.start_new_school_year(
                    name=name, start_date=start_date, end_date=end_date, class_names=class_names, placements=placements,
                )
            except ValueError as exc:
                error = str(exc)
            else:
                messages.success(
                    request,
                    f"Année {new_year} commencée : {summary['moved']} élève(s) passé(s) dans leur nouvelle classe, "
                    f"{summary['archived']} archivé(s), {summary['unplaced']} sans classe, "
                    f"{summary['open_loans']} emprunt(s) d'années précédentes encore en cours.",
                )
                return redirect("school_year_overview")
        if not error:
            students = list(school_year_service.students_to_place())
            for student in students:
                student.suggested = _suggested_destination(student.school_class.name, class_names)
            return render(request, "library/school_year_placements.html", {
                "current_year": current, "name": name, "start_date": start_date, "end_date": end_date,
                "class_names": class_names, "class_names_text": class_names_text,
                "students": students, "leaves_school": school_year_service.LEAVES_SCHOOL,
                "open_loans": Loan.objects.filter(return_date__isnull=True).select_related("copy__book", "borrower", "school_class").order_by("borrower__last_name"),
            })
    return render(request, "library/school_year_new.html", {
        "current_year": current, "name": name, "start_date": start_date, "end_date": end_date,
        "class_names_text": class_names_text, "error": error,
    })


LABEL_COLUMNS, LABEL_ROWS = 3, 8  # A4 sheet of 70 x 37 mm stickers
LABELS_PER_SHEET = LABEL_COLUMNS * LABEL_ROWS


def _render_label_sheets(request, heading, back_url, items):
    try:
        start = min(max(int(request.GET.get("start", 1)), 1), LABELS_PER_SHEET)
    except ValueError:
        start = 1
    cells = [None] * (start - 1) + items
    sheets = [cells[index:index + LABELS_PER_SHEET] for index in range(0, len(cells), LABELS_PER_SHEET)]
    return render(request, "library/label_sheet.html", {
        "heading": heading, "back_url": back_url, "sheets": sheets, "label_count": len(items),
        "start": start, "positions": range(1, LABELS_PER_SHEET + 1),
    })


@staff_member_required(login_url="staff_login")
def class_label_sheet(request, pk):
    school_class = get_object_or_404(SchoolClass, pk=pk)
    students = school_class.borrowers.filter(active=True).order_by("last_name", "first_name")
    items = [
        {"title": student.first_name, "emphasis": student.last_name.upper(), "subtitle": school_class.name, "qr_svg": mark_safe(svg_qr(student.qr_code))}
        for student in students
    ]
    return _render_label_sheets(request, f"QR codes de la classe {school_class}", reverse("school_classes"), items)


@staff_member_required(login_url="staff_login")
def copy_label_sheet(request):
    copies = Copy.objects.exclude(status=Copy.Status.ARCHIVED).select_related("book").order_by("book__title", "copy_number")
    book = get_object_or_404(Book, pk=request.GET["book"]) if request.GET.get("book") else None
    book_ids = []
    for value in request.GET.getlist("books"):
        try:
            book_ids.append(uuid.UUID(value))
        except ValueError:
            continue
    if book:
        copies = copies.filter(book=book)
    elif book_ids:
        copies = copies.filter(book__pk__in=book_ids)
    else:
        copy_ids = []
        for value in request.GET.getlist("copy"):
            try:
                copy_ids.append(uuid.UUID(value))
            except ValueError:
                continue
        copies = copies.filter(pk__in=copy_ids)
    items = [
        {"title": copy.book.title, "emphasis": "", "subtitle": f"Exemplaire n°{copy.copy_number}", "qr_svg": mark_safe(svg_qr(copy.qr_code))}
        for copy in copies
    ]
    back_url = book.get_absolute_url() if book else reverse("book_list")
    return _render_label_sheets(request, f"Étiquettes : {book.title}" if book else "Étiquettes de livres", back_url, items)


@staff_member_required(login_url="staff_login")
def desk(request):
    """Écran principal de l'enseignante : prêt et retour à la douchette."""
    from . import desk as desk_service

    scanner = desk_service.Desk(request.session)
    outcome = None
    found_borrowers = found_books = None
    if request.method == "POST":
        if request.POST.get("action") == "clear":
            scanner.clear()
            outcome = {"level": "info", "text": "Élève désélectionné."}
        elif request.POST.get("action") == "return":
            try:
                outcome = scanner.return_copy(uuid.UUID(request.POST.get("copy", "")))
            except ValueError:
                outcome = {"level": "error", "text": "Exemplaire inconnu."}
        else:
            text = request.POST.get("code", "").strip()
            if text:
                try:
                    outcome = scanner.scan(text)
                except ValueError as exc:
                    outcome = {"level": "error", "text": str(exc)}
                if outcome is None:
                    found_borrowers, found_books = desk_service.search(text)
                    if not found_borrowers and not found_books:
                        outcome = {"level": "error", "text": f"Aucun élève ni livre ne correspond à « {text} »."}
        scanner.save()
    elif request.GET.get("q", "").strip():
        found_borrowers, found_books = desk_service.search(request.GET["q"].strip())
        if not found_borrowers and not found_books:
            outcome = {"level": "error", "text": f"Aucun élève ni livre ne correspond à « {request.GET['q'].strip()} »."}
    borrower = scanner.borrower
    scanner.save()
    return render(request, "library/desk.html", {
        "outcome": outcome,
        "borrower": borrower,
        "borrower_label": desk_service.describe(borrower) if borrower else "",
        "borrower_loans": borrower.loans.filter(return_date__isnull=True).select_related("copy__book") if borrower else [],
        "found_borrowers": found_borrowers,
        "found_books": found_books,
        "log": scanner.log,
        "timeout_minutes": desk_service.BORROWER_TIMEOUT_SECONDS // 60,
    })

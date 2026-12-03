from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.views import LoginView
from django.shortcuts import redirect, render
from django.urls import reverse

from .forms import StaffAuthenticationForm
from .models import UserPreference


def account_exists():
    return get_user_model().objects.exists()


class StaffLoginView(LoginView):
    template_name = "registration/login.html"
    authentication_form = StaffAuthenticationForm

    def dispatch(self, request, *args, **kwargs):
        # Fresh installation: nobody can log in yet, create the first account instead.
        if not account_exists():
            return redirect("first_admin")
        return super().dispatch(request, *args, **kwargs)

    def get_default_redirect_url(self):
        start_page = UserPreference.objects.filter(user=self.request.user).values_list("start_page", flat=True).first()
        if start_page not in UserPreference.StartPage.values:
            start_page = UserPreference.StartPage.DESK
        return reverse(start_page)


class FirstAdministratorForm(UserCreationForm):
    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username",)


def first_admin(request):
    """Create the first administrator from the browser, only while no account exists."""
    if account_exists():
        return redirect("staff_login")
    form = FirstAdministratorForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save(commit=False)
        user.is_staff = True
        user.is_superuser = True
        user.save()
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        messages.success(request, "Compte administrateur créé. Notez bien votre identifiant et votre mot de passe.")
        return redirect("dashboard")
    return render(request, "registration/first_admin.html", {"form": form})

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse


@pytest.mark.django_db
def test_login_page_sends_a_fresh_installation_to_first_start(client):
    response = client.get(reverse("staff_login"))

    assert response.status_code == 302
    assert response["Location"] == reverse("first_admin")


@pytest.mark.django_db
def test_first_start_creates_a_logged_in_administrator(client):
    response = client.post(reverse("first_admin"), {
        "username": "directrice",
        "password1": "Lecture-2026",
        "password2": "Lecture-2026",
    })

    user = get_user_model().objects.get(username="directrice")
    assert user.is_superuser and user.is_staff and user.check_password("Lecture-2026")
    assert response["Location"] == reverse("dashboard")
    assert client.get(reverse("dashboard")).status_code == 200


@pytest.mark.django_db
def test_first_start_rejects_mismatched_passwords(client):
    response = client.post(reverse("first_admin"), {
        "username": "directrice",
        "password1": "Lecture-2026",
        "password2": "Autre-2026",
    })

    assert response.status_code == 200
    assert not get_user_model().objects.exists()


@pytest.mark.django_db
def test_first_start_is_closed_once_an_administrator_exists(client):
    get_user_model().objects.create_superuser("directrice", "", "Lecture-2026")

    assert client.get(reverse("first_admin"))["Location"] == reverse("staff_login")
    client.post(reverse("first_admin"), {"username": "intrus", "password1": "Lecture-2026", "password2": "Lecture-2026"})
    assert not get_user_model().objects.filter(username="intrus").exists()
    assert client.get(reverse("staff_login")).status_code == 200

"""Sign in with Google: the token check and the login endpoint (Google's network call is stubbed)."""
import secrets

import httpx
import pytest

from app import auth as A

CLIENT_ID = "123-test.apps.googleusercontent.com"


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def _tokeninfo(monkeypatch, status=200, **claims):
    body = {"aud": CLIENT_ID, "iss": "https://accounts.google.com", "email": "Asha@Gmail.com",
            "email_verified": "true", "name": "Asha", **claims}
    monkeypatch.setattr(A, "GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(A.httpx, "get", lambda *a, **k: _Resp(status, body))


def test_valid_token_gives_lowercased_email(monkeypatch):
    _tokeninfo(monkeypatch)
    assert A.verify_google_id_token("x" * 30) == {"email": "asha@gmail.com", "name": "Asha"}


@pytest.mark.parametrize("claims, status", [
    ({"aud": "someone-else.apps.googleusercontent.com"}, 200),  # issued for another app
    ({"iss": "evil.example.com"}, 200),
    ({"email_verified": "false"}, 200),
    ({}, 400),  # Google says the token is invalid or expired
])
def test_untrusted_tokens_are_refused(monkeypatch, claims, status):
    _tokeninfo(monkeypatch, status=status, **claims)
    with pytest.raises(A.GoogleAuthError):
        A.verify_google_id_token("x" * 30)


def test_unconfigured_or_unreachable_google_is_an_auth_error(monkeypatch):
    monkeypatch.setattr(A, "GOOGLE_CLIENT_ID", "")
    with pytest.raises(A.GoogleAuthError):
        A.verify_google_id_token("x" * 30)

    def down(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(A, "GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(A.httpx, "get", down)
    with pytest.raises(A.GoogleAuthError):
        A.verify_google_id_token("x" * 30)


def test_google_login_creates_then_reuses_the_account(client, monkeypatch):
    email = f"g-{secrets.token_hex(4)}@gmail.com"
    monkeypatch.setattr(A, "verify_google_id_token", lambda c: {"email": email, "name": "Asha"})
    first = client.post("/api/auth/google", json={"credential": "x" * 30}).json()
    assert first["new_user"] is True and first["profile"]["email"] == email
    second = client.post("/api/auth/google", json={"credential": "x" * 30}).json()
    assert second["new_user"] is False and second["profile"]["user_id"] == first["profile"]["user_id"]
    me = client.get("/api/me", headers={"authorization": f"Bearer {second['token']}"})
    assert me.status_code == 200 and me.json()["email"] == email


def test_google_login_joins_an_existing_password_account(client, monkeypatch):
    email = f"p-{secrets.token_hex(4)}@gmail.com"
    made = client.post("/api/auth/signup", json={"email": email, "password": "secret12", "diet": "jain"}).json()
    monkeypatch.setattr(A, "verify_google_id_token", lambda c: {"email": email, "name": None})
    r = client.post("/api/auth/google", json={"credential": "x" * 30}).json()
    assert r["new_user"] is False and r["profile"]["user_id"] == made["profile"]["user_id"] and r["profile"]["diet"] == "jain"


def test_bad_google_token_is_401_and_config_endpoint_works(client, monkeypatch):
    def refuse(c):
        raise A.GoogleAuthError("Google sign-in failed or expired")
    monkeypatch.setattr(A, "verify_google_id_token", refuse)
    r = client.post("/api/auth/google", json={"credential": "x" * 30})
    assert r.status_code == 401 and "expired" in r.json()["detail"]
    assert "google_client_id" in client.get("/api/auth/config").json()

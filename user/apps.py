from django.apps import AppConfig


class UserConfig(AppConfig):
    name = 'user'

    def ready(self):
        # Registers the OpenAPI extension for CookieJWTAuthentication.
        from user import schema  # noqa: F401

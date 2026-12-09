"""OpenAPI description of CookieJWTAuthentication.

drf-spectacular ships an extension for SimpleJWT's JWTAuthentication, but it
matches that exact class, not subclasses. Without this one every endpoint was
documented with no authentication at all and the schema build warned about it.
"""
from drf_spectacular.contrib.rest_framework_simplejwt import SimpleJWTScheme


class CookieJWTScheme(SimpleJWTScheme):
    target_class = "user.authentication.CookieJWTAuthentication"
    name = "jwtAuth"

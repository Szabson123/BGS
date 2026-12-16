from django.urls import path
from .views import (
    LoginAPIView,
    LogoutAPIView,
    MeAPIView,
    MainPageAPIView,
    SessionPreferenceAPIView,
    CsrfAPIView,
    AdminCreateUserView,
    CreateProductionUserView,
    FirstPasswordSetView,
    ResetUserPasswordView
)


urlpatterns = [
    path("auth/login/", LoginAPIView.as_view()),
    path("auth/logout/", LogoutAPIView.as_view()),
    path("auth/me/", MeAPIView.as_view()),
    path("auth/me/main-page/", MainPageAPIView.as_view(), name='user-main-page'),
    path("auth/me/session-preference/", SessionPreferenceAPIView.as_view(), name='user-session-preference'),
    path("auth/csrf/", CsrfAPIView.as_view()),
    path("users/create-by-admin/", AdminCreateUserView.as_view(), name='create-ur-user'),
    path("users/create-production-user/", CreateProductionUserView.as_view(), name='create-production-user'),
    path("users/first-password-set/", FirstPasswordSetView.as_view(), name='first-password-set'),
    path('users/reset-password/', ResetUserPasswordView.as_view(), name='reset-user-password'),
]
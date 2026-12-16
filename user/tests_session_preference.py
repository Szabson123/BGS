from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase


class NeverStayLoggedInTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='jkow', password='haslo123', is_active=True, is_in_change_password=False)

    def _login(self):
        return self.client.post('/api/user/auth/login/', {'username': 'jkow', 'password': 'haslo123'}, format='json')

    def test_default_login_keeps_persistent_session(self):
        self._login()
        self.assertFalse(self.client.session.get_expire_at_browser_close())

    def test_login_with_flag_uses_browser_session_cookie(self):
        self.user.never_stay_logged_in = True
        self.user.save()
        resp = self._login()
        self.assertTrue(resp.data['never_stay_logged_in'])
        self.assertTrue(self.client.session.get_expire_at_browser_close())

    def test_toggle_applies_to_current_session(self):
        self._login()
        resp = self.client.patch('/api/user/auth/me/session-preference/', {'never_stay_logged_in': True}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['never_stay_logged_in'])
        self.assertTrue(self.client.session.get_expire_at_browser_close())

        self.client.patch('/api/user/auth/me/session-preference/', {'never_stay_logged_in': False}, format='json')
        self.assertFalse(self.client.session.get_expire_at_browser_close())
        self.user.refresh_from_db()
        self.assertFalse(self.user.never_stay_logged_in)

from django.test import TestCase, Client
from django.contrib.auth.models import User
from accounts.models import Profile

class AccountsTestCase(TestCase):
    def setUp(self):
        self.client = Client()

    def test_signup_and_otp_generation(self):
        response = self.client.post('/signup/', {
            'username': 'newuser',
            'email': 'newuser@example.com',
            'password': 'Password123!',
            'confirm_password': 'Password123!',
            'plan': 'basic'
        })
        self.assertEqual(response.status_code, 302)
        user = User.objects.filter(username='newuser').first()
        self.assertIsNotNone(user)
        self.assertFalse(user.is_active)
        self.assertIsNotNone(user.profile.otp)

    def test_login_flow(self):
        user = User.objects.create_user(username='activeuser', email='active@example.com', password='Password123!')
        user.is_active = True
        user.save()
        user.profile.is_verified = True
        user.profile.save()

        response = self.client.post('/login/', {
            'username': 'activeuser',
            'password': 'Password123!'
        })
        self.assertEqual(response.status_code, 302)

    def test_forgot_password_duplicate_email_no_crash(self):
        # Two users sharing same email should not crash with MultipleObjectsReturned 500
        User.objects.create_user(username='user1', email='duplicate@example.com', password='Password123!')
        User.objects.create_user(username='user2', email='duplicate@example.com', password='Password123!')
        response = self.client.post('/forgot-password/', {'email': 'duplicate@example.com'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/reset-password/')

    def test_unverified_user_login_sends_otp(self):
        user = User.objects.create_user(username='unverified', email='unverified@example.com', password='Password123!')
        user.is_active = False
        user.save()
        user.profile.is_verified = False
        user.profile.save()

        response = self.client.post('/login/', {
            'username': 'unverified',
            'password': 'Password123!'
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn('/verify-otp/', response.url)
        user.profile.refresh_from_db()
        self.assertIsNotNone(user.profile.otp)

    def test_otp_generation_resets_failed_attempts(self):
        user = User.objects.create_user(username='otptest', email='otp@example.com', password='Password123!')
        profile = user.profile
        profile.otp_failed_attempts = 4
        profile.save()
        otp = profile.generate_otp()
        self.assertEqual(len(otp), 6)
        self.assertTrue(otp.isdigit())
        # generate_otp must NOT reset failed attempts while no lockout has expired
        self.assertEqual(profile.otp_failed_attempts, 4)

    def test_cache_based_rate_limiting_persists_across_cleared_cookies(self):
        from django.core.cache import cache
        cache.clear()

        # Trigger failed logins up to limit (10 attempts)
        for _ in range(10):
            self.client.post('/login/', {'username': 'ratelimituser', 'password': 'wrongpassword'})

        # 11th attempt should be blocked by rate limit
        response = self.client.post('/login/', {'username': 'ratelimituser', 'password': 'wrongpassword'})
        self.assertContains(response, "Too many login attempts")

        # Clear client session cookies to simulate cookie deletion
        self.client.cookies.clear()

        # Attempt with cleared cookie should STILL be rate limited
        response_cleared = self.client.post('/login/', {'username': 'ratelimituser', 'password': 'wrongpassword'})
        self.assertContains(response_cleared, "Too many login attempts")

    def test_forgot_password_nonexistent_email_does_not_bounce(self):
        # Request reset for an unknown email
        response = self.client.post('/forgot-password/', {'email': 'unknown@example.com'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/reset-password/')

        # Follow redirect - should render the reset page with form, not bounce back to forgot_password
        follow_response = self.client.get('/reset-password/')
        self.assertEqual(follow_response.status_code, 200)

        # Submitting an OTP for nonexistent email returns standard invalid OTP error without account enumeration
        post_response = self.client.post('/reset-password/', {
            'otp': '123456',
            'new_password': 'NewPassword123!',
            'confirm_new_password': 'NewPassword123!'
        })
        self.assertEqual(post_response.status_code, 200)
        self.assertContains(post_response, "Invalid or expired OTP")

    def test_decrypt_api_key_invalid_token_returns_empty_string(self):
        user = User.objects.create_user(username='decryptuser', email='decrypt@example.com', password='Password123!')
        profile = user.profile
        # Corrupted fernet token
        profile.encrypted_gemini_key = b"gAAAAABinvalid_fernet_token_or_changed_secret_key"
        profile.save()
        # Should gracefully return empty string without raising InvalidToken exception
        self.assertEqual(profile.get_gemini_key(), "")
        self.assertEqual(profile.get_masked_gemini_key(), "")

    def test_signup_duplicate_does_not_redirect_to_verify_otp(self):
        User.objects.create_user(username='existinguser', email='existing@example.com', password='Password123!')
        response = self.client.post('/signup/', {
            'username': 'existinguser',
            'email': 'different@example.com',
            'password': 'Password123!',
            'confirm_password': 'Password123!',
            'plan': 'basic'
        })
        # Should not redirect to verify-otp
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "This username is already taken.")

    def test_client_ip_proxy_spoofing_protection(self):
        from accounts.views import get_client_ip
        from django.test.client import RequestFactory
        factory = RequestFactory()
        
        # When TRUST_PROXY_HEADERS is False, X-Forwarded-For should be ignored
        request = factory.get('/', HTTP_X_FORWARDED_FOR='203.0.113.195', REMOTE_ADDR='198.51.100.1')
        ip = get_client_ip(request)
        self.assertEqual(ip, '198.51.100.1')

    def test_dynamic_token_usage_in_settings_and_api(self):
        """
        Verify that settings view and user_usage_api calculate and render real-time dynamic tokens,
        completely replacing the previous hardcoded 142,500 token values.
        """
        from llm_engine.models import LLMCallLog
        user = User.objects.create_user(username='usage_user', email='usage@example.com', password='Password123!')
        user.profile.is_verified = True
        user.profile.plan = 'basic'
        user.profile.save()
        self.client.login(username='usage_user', password='Password123!')

        # 1. New user with 0 tokens used
        res = self.client.get('/settings/')
        self.assertEqual(res.status_code, 200)
        self.assertIn('usage', res.context)
        self.assertEqual(res.context['usage']['monthly_tokens'], 0)
        self.assertEqual(res.context['usage']['monthly_quota'], 1_000_000)
        content = res.content.decode('utf-8')
        self.assertNotIn('142,500', content)
        self.assertIn('0', content)
        self.assertIn('1,000,000 Tokens', content)

        # 2. Add realistic LLM usage logs for this user
        LLMCallLog.objects.create(
            user=user,
            purpose='codegen',
            provider='gemini',
            model_id='gemini-2.5-flash',
            input_tokens=15000,
            output_tokens=35000,
            success=True
        )
        LLMCallLog.objects.create(
            user=user,
            purpose='chat',
            provider='gemini',
            model_id='gemini-2.5-flash',
            input_tokens=2500,
            output_tokens=7500,
            success=True
        )

        res2 = self.client.get('/settings/')
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.context['usage']['monthly_tokens'], 60000)
        self.assertEqual(res2.context['usage']['monthly_tokens_formatted'], '60,000')
        self.assertEqual(res2.context['usage']['total_calls_this_month'], 2)
        content2 = res2.content.decode('utf-8')
        self.assertIn('60,000', content2)
        self.assertNotIn('142,500', content2)

        # 3. Check JSON API endpoint
        api_res = self.client.get('/api/user/usage/')
        self.assertEqual(api_res.status_code, 200)
        data = api_res.json()
        self.assertEqual(data['monthly_tokens'], 60000)
        self.assertEqual(data['monthly_quota'], 1000000)
        self.assertEqual(data['total_calls_this_month'], 2)
        self.assertEqual(data['usage_percentage'], '6.0')

    def test_plan_quota_scaling(self):
        """
        Verify that monthly token quotas scale according to plan tiers.
        """
        user = User.objects.create_user(username='pro_user', email='pro@example.com', password='Password123!')
        user.profile.is_verified = True
        user.profile.plan = 'pro'
        user.profile.save()
        self.client.login(username='pro_user', password='Password123!')

        from accounts.views import get_user_usage_stats
        stats_pro = get_user_usage_stats(user)
        self.assertEqual(stats_pro['monthly_quota'], 5_000_000)
        self.assertEqual(stats_pro['monthly_quota_formatted'], '5,000,000')

        user.profile.plan = 'premium'
        user.profile.save()
        stats_prem = get_user_usage_stats(user)
        self.assertEqual(stats_prem['monthly_quota'], 20_000_000)
        self.assertEqual(stats_prem['monthly_quota_formatted'], '20,000,000')

    def test_settings_update_subscription_plan(self):
        """
        Verify that a user can change or upgrade their subscription plan via settings.
        """
        user = User.objects.create_user(username='sub_user', email='sub@example.com', password='Password123!')
        user.profile.is_verified = True
        user.profile.plan = 'basic'
        user.profile.save()
        self.client.login(username='sub_user', password='Password123!')

        # Upgrade to pro
        response = self.client.post('/settings/', {
            'action': 'update_plan',
            'plan': 'pro'
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn('/settings/#billing', response.url)

        user.profile.refresh_from_db()
        self.assertEqual(user.profile.plan, 'pro')

        # Check settings view renders the updated pro plan
        get_res = self.client.get('/settings/')
        self.assertEqual(get_res.status_code, 200)
        self.assertContains(get_res, 'Pro Developer')
        self.assertContains(get_res, '5,000,000 Tokens')

    def test_locked_account_stays_locked_after_forgot_password(self):
        from django.utils import timezone
        from django.core.cache import cache
        cache.clear()

        user = User.objects.create_user(username='locked_u', email='locked@example.com', password='Password123!')
        profile = user.profile
        profile.generate_otp()

        # 5 wrong OTPs lock the account
        for _ in range(5):
            ok, _ = profile.verify_otp_with_reason('000000')
            self.assertFalse(ok)
        profile.refresh_from_db()
        self.assertIsNotNone(profile.otp_lockout_until)
        self.assertGreater(profile.otp_lockout_until, timezone.now())

        # Clear resend cooldown so forgot-password could even reach generate_otp if unguarded
        profile.otp_last_resent_at = None
        profile.save(update_fields=['otp_last_resent_at'])

        resp = self.client.post('/forgot-password/', {'email': 'locked@example.com'})
        self.assertEqual(resp.status_code, 302)

        profile.refresh_from_db()
        self.assertIsNotNone(profile.otp_lockout_until)
        self.assertGreater(profile.otp_lockout_until, timezone.now())
        self.assertGreaterEqual(profile.otp_failed_attempts, 5)

        # Verification must still be blocked while locked
        ok, reason = profile.verify_otp_with_reason(profile.otp)
        self.assertFalse(ok)
        self.assertIn('Too many failed verification attempts', reason)

        # Once lockout expires, generate_otp / verify_otp resets it
        profile.otp_lockout_until = timezone.now() - timezone.timedelta(minutes=1)
        profile.save(update_fields=['otp_lockout_until'])
        new_otp = profile.generate_otp()
        self.assertEqual(profile.otp_failed_attempts, 0)
        self.assertIsNone(profile.otp_lockout_until)
        ok_after, _ = profile.verify_otp_with_reason(new_otp)
        self.assertTrue(ok_after)

    def test_repeated_forgot_password_and_unverified_login_do_not_send_repeated_emails(self):
        from unittest.mock import patch
        from django.core.cache import cache
        cache.clear()

        user = User.objects.create_user(username='cooldown_u', email='cooldown@example.com', password='Password123!')
        user.is_active = False
        user.save()
        user.profile.is_verified = False
        user.profile.save()

        # 1. Repeated /forgot-password/ calls send only 1 email and keep generic message
        with patch('accounts.views.send_mail') as mock_mail:
            r1 = self.client.post('/forgot-password/', {'email': 'cooldown@example.com'}, follow=True)
            r2 = self.client.post('/forgot-password/', {'email': 'cooldown@example.com'}, follow=True)
            self.assertEqual(mock_mail.call_count, 1)
            self.assertContains(r1, "If an account exists with this email address")
            self.assertContains(r2, "If an account exists with this email address")

        # 2. Repeated unverified /login/ calls within cooldown send only 1 email
        user.profile.otp_last_resent_at = None
        user.profile.save(update_fields=['otp_last_resent_at'])
        with patch('accounts.views.send_mail') as mock_mail:
            self.client.post('/login/', {'username': 'cooldown_u', 'password': 'Password123!'})
            self.client.post('/login/', {'username': 'cooldown_u', 'password': 'Password123!'})
            self.assertEqual(mock_mail.call_count, 1)

    def test_otp_expiry_matches_setting_email_text_and_frontend_timer(self):
        from unittest.mock import patch
        from django.test import override_settings
        from django.utils import timezone

        with override_settings(OTP_EXPIRY_MINUTES=7):
            with patch('accounts.views.send_mail') as mock_mail:
                resp = self.client.post('/signup/', {
                    'username': 'expiry_u',
                    'email': 'expiry@example.com',
                    'password': 'Password123!',
                    'confirm_password': 'Password123!',
                    'plan': 'basic',
                })
                self.assertEqual(resp.status_code, 302)
                self.assertEqual(mock_mail.call_count, 1)
                email_body = mock_mail.call_args.args[1]
                self.assertIn('7 minutes', email_body)

            # Verify frontend timer on verify_otp matches OTP_EXPIRY_MINUTES (07:00 / 420s)
            page = self.client.get('/verify-otp/')
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, '07:00')
            self.assertContains(page, '420')

            # Verify model check enforces OTP_EXPIRY_MINUTES=7
            user = User.objects.get(username='expiry_u')
            profile = user.profile
            otp = profile.otp
            profile.otp_created_at = timezone.now() - timezone.timedelta(minutes=6)
            profile.save(update_fields=['otp_created_at'])
            ok_6m, _ = profile.verify_otp_with_reason(otp)
            self.assertTrue(ok_6m)

            profile.otp_created_at = timezone.now() - timezone.timedelta(minutes=8)
            profile.save(update_fields=['otp_created_at'])
            ok_8m, reason_8m = profile.verify_otp_with_reason(otp)
            self.assertFalse(ok_8m)
            self.assertIn('expired', reason_8m.lower())



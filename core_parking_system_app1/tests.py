import shutil
import tempfile
from unittest.mock import patch
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth.models import User
from datetime import timedelta
from .models import Floor, ParkingSlot, Vehicle, EVChargingSession, SecurityIncident, ANPRGateLog, ProfileSettings
from .rto_validator import validate_and_normalize_plate
from .anpr_engine import generate_demo_plate_image, repair_indian_plate_ocr


class EnterpriseSystemTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.config = ProfileSettings.objects.create(
            facility_name="ParkSmart Pro Enterprise Multi-Level & EV Hub",
            hourly_rate=30.00,
            ev_rate_per_kwh=15.00,
            total_capacity=48
        )
        self.floor_b1 = Floor.objects.create(floor_number=-1, code='B1', name='Basement B1 (EV Hub)', total_slots=12, is_ev_enabled=True)
        self.floor_g = Floor.objects.create(floor_number=0, code='G', name='Ground Floor', total_slots=12, is_ev_enabled=False)
        self.floor_f1 = Floor.objects.create(floor_number=1, code='F1', name='Level 1', total_slots=12, is_ev_enabled=False)
        self.floor_f2 = Floor.objects.create(floor_number=2, code='F2', name='Level 2', total_slots=12, is_ev_enabled=False)

        self.ev_slot = ParkingSlot.objects.create(slot_number='B1-EV-01', floor=self.floor_b1, slot_type='EV Charging', is_ev_bay=True)
        self.suv_slot = ParkingSlot.objects.create(slot_number='G-01', floor=self.floor_g, slot_type='SUV')
        self.std_slot = ParkingSlot.objects.create(slot_number='F1-01', floor=self.floor_f1, slot_type='Standard')

        # Create enterprise staff stakeholder accounts
        self.admin_user = User.objects.create_superuser('admin', 'admin@parksmart.in', 'admin123')
        self.manager_user = User.objects.create_user('manager', 'manager@parksmart.in', 'manager123', is_staff=True)
        self.operator_user = User.objects.create_user('operator', 'operator@parksmart.in', 'operator123')
        self.guard_user = User.objects.create_user('guard', 'guard@parksmart.in', 'guard123')

    def test_poka_yoke_rto_validator(self):
        """Test strict rejection of invalid RTO district codes (e.g. UK-87)."""
        is_valid, msg, _ = validate_and_normalize_plate('UK-87-AK-1234')
        self.assertFalse(is_valid)
        self.assertIn("Poka-Yoke", msg)
        self.assertIn("UK-01 to UK-20", msg)

        is_valid, norm, details = validate_and_normalize_plate('uk04ak1234')
        self.assertTrue(is_valid)
        self.assertEqual(norm, 'UK-04-AK-1234')
        self.assertEqual(details['district_name'], 'Nainital / Haldwani')

    def test_unauthenticated_workstation_access_blocked(self):
        """Unauthenticated access to all internal enterprise workstations is strictly blocked."""
        # Landing page is public
        resp = self.client.get(reverse('landing_auth'))
        self.assertEqual(resp.status_code, 200)

        # Protected endpoints must redirect unauthenticated visitors
        for url_name in ['admin_console', 'manager_console', 'operator_terminal', 'security_console', 'parking_history']:
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 302)

    def test_guard_cannot_access_admin_or_manager(self):
        """Security Guard account CANNOT access Admin Console, Manager Ops, or Operator Terminal."""
        self.client.login(username='guard', password='guard123')

        # Guard can access security console
        resp = self.client.get(reverse('security_console'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Security Guard Console")

        # Guard attempting to access Admin Console is BLOCKED!
        resp = self.client.get(reverse('admin_console'), follow=True)
        self.assertContains(resp, "Access Denied")
        self.assertContains(resp, "Security Guard Console")  # redirected back to guard console

        # Guard attempting to access Manager Console is BLOCKED!
        resp = self.client.get(reverse('manager_console'), follow=True)
        self.assertContains(resp, "Access Denied")

        # Guard attempting to access Operator Terminal is BLOCKED!
        resp = self.client.get(reverse('operator_terminal'), follow=True)
        self.assertContains(resp, "Access Denied")

    def test_admin_supervisory_access(self):
        """Admin has executive access across all operational workstations."""
        self.client.login(username='admin', password='admin123')

        resp = self.client.get(reverse('admin_console'))
        self.assertEqual(resp.status_code, 200)

        resp = self.client.get(reverse('manager_console'))
        self.assertEqual(resp.status_code, 200)

        resp = self.client.get(reverse('operator_terminal'))
        self.assertEqual(resp.status_code, 200)

        resp = self.client.get(reverse('security_console'))
        self.assertEqual(resp.status_code, 200)

    def test_credential_authentication_flow(self):
        """Test verification of credentials and rejection of invalid passwords."""
        # 1. Invalid password fails
        resp = self.client.post(reverse('landing_auth'), {
            'login_action': '1',
            'username': 'admin',
            'password': 'wrongpassword'
        }, follow=True)
        self.assertContains(resp, "Authentication Failed")

        # 2. Valid credentials succeed and route appropriately
        resp = self.client.post(reverse('landing_auth'), {
            'login_action': '1',
            'username': 'admin',
            'password': 'admin123'
        }, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Admin / Owner")

    def test_poka_yoke_check_in_rejection_in_form(self):
        """Check-in form blocks invalid UK-87 plate for logged-in operator."""
        self.client.login(username='operator', password='operator123')
        resp = self.client.post(reverse('add_vehicle'), {
            'license_plate': 'UK-87-AB-1234',
            'vehicle_type': 'Sedan',
        }, follow=True)
        self.assertEqual(Vehicle.objects.filter(license_plate__contains='UK-87').count(), 0)
        self.assertContains(resp, "Poka-Yoke")

    def test_valid_check_in_and_smart_slot_allocation(self):
        """Check-in with valid plate automatically assigns free bay."""
        self.client.login(username='operator', password='operator123')
        resp = self.client.post(reverse('add_vehicle'), {
            'license_plate': 'UK-04-AK-5521',
            'vehicle_type': 'SUV',
        }, follow=True)
        self.assertEqual(resp.status_code, 200)
        veh = Vehicle.objects.get(license_plate='UK-04-AK-5521')
        self.assertIsNotNone(veh.slot)
        self.assertTrue(veh.slot.is_occupied)

    def test_ev_fast_charging_and_billing(self):
        """EV check-in initiates EV session and computes combined fee on checkout."""
        self.client.login(username='operator', password='operator123')
        resp = self.client.post(reverse('add_vehicle'), {
            'license_plate': 'UK-04-EV-2024',
            'vehicle_type': 'Electric Vehicle (EV)',
            'is_ev': True,
            'ev_charging_requested': True,
        }, follow=True)
        veh = Vehicle.objects.get(license_plate='UK-04-EV-2024')
        self.assertTrue(veh.is_ev)
        self.assertTrue(hasattr(veh, 'ev_session'))

        veh.entry_time = timezone.now() - timedelta(hours=2, minutes=30)
        veh.save()
        veh.ev_session.energy_kwh = 20.0
        veh.ev_session.save()

        checkout_resp = self.client.get(reverse('exit_vehicle', kwargs={'vehicle_id': veh.id}), follow=True)
        self.assertEqual(checkout_resp.status_code, 200)
        veh.refresh_from_db()
        self.assertEqual(veh.status, 'Exited')
        self.assertEqual(float(veh.parking_fee), 90.0)
        self.assertEqual(float(veh.ev_charging_fee), 300.0)
        self.assertEqual(float(veh.fee), 390.0)
        self.assertFalse(veh.slot.is_occupied)

    def test_hourly_rate_without_daily_cap(self):
        """Multi-day parking scales strictly by per-hour rate with no daily limit."""
        self.client.login(username='operator', password='operator123')
        self.client.post(reverse('add_vehicle'), {
            'license_plate': 'UK-04-AK-9988',
            'vehicle_type': 'Sedan',
        }, follow=True)
        veh = Vehicle.objects.get(license_plate='UK-04-AK-9988')
        veh.entry_time = timezone.now() - timedelta(hours=29, minutes=30)
        veh.save()

        self.client.get(reverse('exit_vehicle', kwargs={'vehicle_id': veh.id}), follow=True)
        veh.refresh_from_db()
        # 30 billed hours * ₹30/hr = ₹900.00 (no ₹250 daily limit)
        self.assertEqual(float(veh.parking_fee), 900.0)
        self.assertEqual(float(veh.fee), 900.0)

    def test_api_validate_plate(self):
        """Test AJAX endpoint for live feedback."""
        resp = self.client.get(reverse('api_validate_plate') + '?plate=UK-87-ZZ-0001')
        data = resp.json()
        self.assertFalse(data['is_valid'])
        self.assertIn("UK-01 to UK-20", data['message'])

        resp = self.client.get(reverse('api_validate_plate') + '?plate=UK-04-AK-5521')
        data = resp.json()
        self.assertTrue(data['is_valid'])
        self.assertEqual(data['normalized'], 'UK-04-AK-5521')

    def test_anpr_positional_ocr_repair(self):
        """Positional OCR repair corrects lookalike misreads (O->0, S->5, I->1)."""
        self.assertEqual(repair_indian_plate_ocr('UKO4AKSS21'), 'UK04AK5521')
        self.assertEqual(repair_indian_plate_ocr('IND DL01EV9800'), 'DL01EV9800')

    def test_anpr_scan_blocks_unauthorized_roles(self):
        """Anonymous users and non-gate roles (e.g. manager) cannot invoke ANPR gate camera scan."""
        img = SimpleUploadedFile('plate.jpg', generate_demo_plate_image('UK-04-AK-5521'), content_type='image/jpeg')
        resp = self.client.post(reverse('api_anpr_scan'), {'image': img})
        self.assertEqual(resp.status_code, 401)

        self.client.login(username='manager', password='manager123')
        img2 = SimpleUploadedFile('plate.jpg', generate_demo_plate_image('UK-04-AK-5521'), content_type='image/jpeg')
        resp = self.client.post(reverse('api_anpr_scan'), {'image': img2})
        self.assertEqual(resp.status_code, 403)

    def test_guard_find_car_locator_and_ev_telemetry(self):
        """Security Guard possesses Find My Car locator, floor vacancy map, and EV telemetry."""
        veh = Vehicle.objects.create(
            license_plate='UK-04-EV-2024',
            vehicle_type='Electric Vehicle (EV)',
            slot=self.ev_slot,
            status='Parked',
            is_ev=True,
            ev_charging_requested=True,
        )
        self.ev_slot.is_occupied = True
        self.ev_slot.save()
        EVChargingSession.objects.create(vehicle=veh, slot=self.ev_slot, status='Charging', energy_kwh=14.0)

        self.client.login(username='guard', password='guard123')
        resp = self.client.get(reverse('security_console') + '?plate_lookup=UK-04-EV-2024')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Find My Car')
        self.assertContains(resp, 'B1-EV-01')
        self.assertContains(resp, '14.00 kWh')
        self.assertContains(resp, 'Basement B1 (EV Hub)')

    @patch('core_parking_system_app1.views.scan_plate_from_image')
    def test_anpr_scan_auto_register_and_duplicate_guard(self, mock_scan):
        """Camera scan auto-registers valid EV plate, opens gate, and blocks duplicate re-scan."""
        temp_media = tempfile.mkdtemp()
        try:
            with override_settings(MEDIA_ROOT=temp_media):
                mock_scan.return_value = {
                    'ocr_available': True,
                    'backend': 'rapidocr',
                    'raw_ocr_text': 'IND | DL 01 EV 4455',
                    'candidate_plate': 'DL01EV4455',
                    'confidence': 96.4,
                    'is_valid_rto': True,
                    'normalized_plate': 'DL-01-EV-4455',
                    'rto_message': 'DL-01-EV-4455',
                    'details': {'state_code': 'DL', 'state_name': 'Delhi', 'rto_number': 1, 'district_name': 'Delhi', 'series': 'EV'},
                }

                self.client.login(username='operator', password='operator123')
                img = SimpleUploadedFile('ev_gate.jpg', generate_demo_plate_image('DL-01-EV-4455', is_ev=True), content_type='image/jpeg')
                resp = self.client.post(reverse('api_anpr_scan'), {'image': img, 'auto_register': 'true'})
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertTrue(data['success'])
                self.assertEqual(data['status'], 'AUTO_REGISTERED')
                self.assertEqual(data['normalized_plate'], 'DL-01-EV-4455')
                self.assertEqual(data['slot_number'], 'B1-EV-01')
                self.assertEqual(data['barrier_entry'], 'OPEN')

                veh = Vehicle.objects.get(license_plate='DL-01-EV-4455')
                self.assertEqual(veh.entry_source, 'ANPR')
                self.assertTrue(veh.is_ev)
                self.assertEqual(ANPRGateLog.objects.filter(status='AUTO_REGISTERED', vehicle=veh).count(), 1)

                # Duplicate scan of same active vehicle must be blocked
                img_dup = SimpleUploadedFile('ev_gate2.jpg', generate_demo_plate_image('DL-01-EV-4455', is_ev=True), content_type='image/jpeg')
                dup_resp = self.client.post(reverse('api_anpr_scan'), {'image': img_dup, 'auto_register': 'true'})
                dup_data = dup_resp.json()
                self.assertFalse(dup_data['success'])
                self.assertEqual(dup_data['status'], 'DUPLICATE_BLOCKED')
                self.assertEqual(Vehicle.objects.filter(license_plate='DL-01-EV-4455', status='Parked').count(), 1)
        finally:
            shutil.rmtree(temp_media, ignore_errors=True)

    @patch('core_parking_system_app1.views.scan_plate_from_image')
    def test_anpr_scan_rejects_invalid_rto_and_logs_incident(self, mock_scan):
        """Camera scan catching UK-87 invalid RTO blocks entry and logs a SecurityIncident."""
        temp_media = tempfile.mkdtemp()
        try:
            with override_settings(MEDIA_ROOT=temp_media):
                mock_scan.return_value = {
                    'ocr_available': True,
                    'backend': 'rapidocr',
                    'raw_ocr_text': 'UK 87 AB 1234',
                    'candidate_plate': 'UK87AB1234',
                    'confidence': 91.2,
                    'is_valid_rto': False,
                    'normalized_plate': '',
                    'rto_message': "Poka-Yoke Error Prevention: 'UK-87' is an invalid RTO registration.",
                    'details': {},
                }

                self.client.login(username='operator', password='operator123')
                img = SimpleUploadedFile('bad_rto.jpg', generate_demo_plate_image('UK-87-AB-1234'), content_type='image/jpeg')
                resp = self.client.post(reverse('api_anpr_scan'), {'image': img, 'auto_register': 'true'})
                data = resp.json()
                self.assertFalse(data['success'])
                self.assertEqual(data['status'], 'REJECTED_INVALID_RTO')
                self.assertEqual(data['barrier_entry'], 'CLOSED')
                self.assertEqual(Vehicle.objects.filter(license_plate__contains='87').count(), 0)
                self.assertEqual(ANPRGateLog.objects.filter(status='REJECTED_INVALID_RTO').count(), 1)
                self.assertEqual(SecurityIncident.objects.filter(license_plate='UK87AB1234').count(), 1)
        finally:
            shutil.rmtree(temp_media, ignore_errors=True)

import json
import math
from datetime import timedelta
from functools import wraps
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth import login, logout, authenticate
from django.contrib.auth.models import User
from django.db.models import Sum, Count, Q
from django.core.files.base import ContentFile
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST

from .models import Floor, ParkingSlot, Vehicle, EVChargingSession, SecurityIncident, ANPRGateLog, ProfileSettings
from .forms import VehicleCheckInForm, VehicleEditForm, ProfileSettingsForm, SecurityIncidentForm
from .rto_validator import validate_and_normalize_plate
from .anpr_engine import decode_image_input, generate_demo_plate_image, scan_plate_from_image


# ---------------------------------------------------------
# CSRF RESILIENCY & CUSTOM FAILURE HANDLER
# ---------------------------------------------------------
@never_cache
def csrf_failure_view(request, reason=""):
    """
    Catches CSRF token rotation or back-button session expiration,
    and smoothly redirects back to the launchpad with a clear alert
    instead of halting with a raw 403 Forbidden screen.
    """
    messages.warning(
        request,
        "Security session refreshed. Please sign in to access your workstation."
    )
    return redirect('landing_auth')


# ---------------------------------------------------------
# RBAC SECURITY ENFORCEMENT & ROLE HELPERS
# ---------------------------------------------------------
def get_user_role(user):
    """Identifies the operational stakeholder role of the user."""
    if not user.is_authenticated:
        return 'anonymous'
    if user.is_superuser or user.username in ['admin', 'harshit008']:
        return 'admin'
    if user.username == 'manager' or (user.is_staff and not user.is_superuser):
        return 'manager'
    if user.username == 'guard':
        return 'guard'
    return 'operator'


def require_role(allowed_roles):
    """
    Strict Role-Based Access Control (RBAC) decorator.
    - If user is not authenticated, redirects to login launchpad with a warning.
    - If user lacks authorized role, blocks entry with an Access Denied (403) alert
      and redirects back to the user's authorized home workstation.
    - Admins possess system-wide executive oversight across all workstations.
    """
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                if request.path.startswith('/api/anpr/'):
                    return JsonResponse({
                        'success': False,
                        'status': 'UNAUTHENTICATED',
                        'message': 'Authentication required to operate ANPR gate scanner.'
                    }, status=401)
                messages.warning(
                    request,
                    "Authentication Required: Please enter your stakeholder credentials to access this workstation."
                )
                return redirect(f"/?next={request.path}")

            user_role = get_user_role(request.user)
            if user_role == 'admin' or user_role in allowed_roles:
                return view_func(request, *args, **kwargs)

            # Strict security denial: Guard trying to access Admin or Manager workstation, etc.
            allowed_labels = ", ".join(r.upper() for r in allowed_roles)
            if request.path.startswith('/api/anpr/'):
                return JsonResponse({
                    'success': False,
                    'status': 'FORBIDDEN',
                    'message': f"Access Denied: '{user_role.upper()}' role cannot invoke ANPR gate scan."
                }, status=403)
            messages.error(
                request,
                f"Access Denied (Security Policy): Your account '{request.user.username}' ({user_role.upper()} role) "
                f"is not authorized to access this workstation. Required role: {allowed_labels}."
            )

            role_destinations = {
                'admin': 'admin_console',
                'manager': 'manager_console',
                'operator': 'operator_terminal',
                'guard': 'security_console',
            }
            return redirect(role_destinations.get(user_role, 'landing_auth'))
        return _wrapped
    return decorator


# ---------------------------------------------------------
# 1. AUTH & PERSONA LAUNCHPAD (LANDING PAGE - /)
# ---------------------------------------------------------
@never_cache
@ensure_csrf_cookie
def landing_auth(request):
    """
    Main authentication entry point. Displays interactive stakeholder
    tiles which trigger credential authentication with zero security bypass.
    Protected by @never_cache and @ensure_csrf_cookie to eliminate stale CSRF tokens.
    """
    settings, _ = ProfileSettings.objects.get_or_create(id=1)

    total_slots = ParkingSlot.objects.count() or 48
    active_count = Vehicle.objects.filter(status='Parked').count()
    free_slots = max(0, total_slots - active_count)
    ev_active_count = EVChargingSession.objects.filter(status='Charging').count()

    selected_role = request.GET.get('role', '')
    next_url = request.GET.get('next', '')

    if request.method == 'POST' and 'login_action' in request.POST:
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '').strip()
        next_target = request.POST.get('next', '').strip()

        user = authenticate(request, username=username, password=password)
        if user is not None:
            # Cleanly switch active session if different user was logged in
            if request.user.is_authenticated and request.user.username != user.username:
                logout(request)

            login(request, user)
            user_role = get_user_role(user)
            messages.success(request, f"Authenticated successfully as {user.first_name or user.username} ({user_role.upper()} Workstation).")

            if next_target and next_target != '/' and not next_target.startswith('/login'):
                return redirect(next_target)

            role_destinations = {
                'admin': 'admin_console',
                'manager': 'manager_console',
                'operator': 'operator_terminal',
                'guard': 'security_console',
            }
            return redirect(role_destinations.get(user_role, 'operator_terminal'))
        else:
            messages.error(
                request,
                f"Authentication Failed: Invalid password for account '{username}'. Please enter valid credentials (demo key: {username}123)."
            )
            selected_role = username

    context = {
        'settings': settings,
        'total_slots': total_slots,
        'active_count': active_count,
        'free_slots': free_slots,
        'ev_active_count': ev_active_count,
        'selected_role': selected_role,
        'next_url': next_url,
    }
    return render(request, 'landing_auth.html', context)


def quick_persona_login(request, persona):
    """
    Eliminates security bypass: redirects user to the authentication launchpad
    with the requested role modal triggered, requiring real password entry.
    """
    return redirect(f"/?role={persona.lower()}")


@never_cache
def logout_view(request):
    logout(request)
    messages.info(request, "You have been signed out. Enter credentials to access a workstation.")
    return redirect('landing_auth')


# ---------------------------------------------------------
# 2. OPERATOR / CASHIER WORKSTATION (/operator/)
# ---------------------------------------------------------
@never_cache
@require_role(['operator'])
def operator_terminal(request):
    """
    Primary operational dashboard for gate operator and cashiers.
    Features multi-floor car visualizer, quick check-in modal with Poka-Yoke RTO,
    and instant checkout billing.
    """
    settings, _ = ProfileSettings.objects.get_or_create(id=1)
    floors = Floor.objects.all().prefetch_related('slots__vehicles')

    active_vehicles = Vehicle.objects.filter(status='Parked').select_related('slot', 'slot__floor', 'ev_session').order_by('-entry_time')
    occupied_count = active_vehicles.count()
    total_slots = ParkingSlot.objects.count()
    available_spots = max(0, total_slots - occupied_count)
    occupancy_pct = int((occupied_count / total_slots) * 100) if total_slots else 0

    # EV Statistics
    active_ev_charging = EVChargingSession.objects.filter(status='Charging')
    active_ev_count = active_ev_charging.count()
    anpr_logs = ANPRGateLog.objects.select_related('vehicle', 'assigned_slot', 'assigned_slot__floor')[:8]
    barrier_entry = request.session.get('barrier_entry', 'CLOSED')

    form = VehicleCheckInForm()

    context = {
        'settings': settings,
        'floors': floors,
        'active_vehicles': active_vehicles,
        'total_slots': total_slots,
        'occupied_count': occupied_count,
        'available_spots': available_spots,
        'occupancy_pct': occupancy_pct,
        'active_ev_count': active_ev_count,
        'anpr_logs': anpr_logs,
        'barrier_entry': barrier_entry,
        'form': form,
    }
    return render(request, 'operator_terminal.html', context)


# Alias for backward compatibility
dashboard = operator_terminal


def _allocate_parking_slot(vehicle_type: str, is_ev: bool, ev_charging_requested: bool, manual_slot=None):
    """Selects the requested slot or smart-assigns an optimal vacant bay across B1/G/F1/F2."""
    if manual_slot and not manual_slot.is_occupied:
        return manual_slot

    if ev_charging_requested or is_ev:
        assigned = ParkingSlot.objects.filter(is_occupied=False, is_ev_bay=True).first()
        if assigned:
            return assigned
    elif vehicle_type == 'SUV':
        assigned = ParkingSlot.objects.filter(is_occupied=False, slot_type='SUV').first()
        if assigned:
            return assigned

    return ParkingSlot.objects.filter(is_occupied=False).first()


def _register_vehicle_to_slot(
    license_plate: str,
    vehicle_type: str,
    is_ev: bool,
    ev_charging_requested: bool,
    entry_source: str = 'Manual',
    manual_slot=None,
    settings=None,
):
    """Shared helper to create a Vehicle, occupy its slot, and start an EV session when needed."""
    if settings is None:
        settings, _ = ProfileSettings.objects.get_or_create(id=1)

    assigned_slot = _allocate_parking_slot(vehicle_type, is_ev, ev_charging_requested, manual_slot=manual_slot)
    if not assigned_slot:
        return None, None

    vehicle = Vehicle.objects.create(
        license_plate=license_plate,
        vehicle_type=vehicle_type,
        slot=assigned_slot,
        status='Parked',
        entry_source=entry_source,
        is_ev=is_ev,
        ev_charging_requested=ev_charging_requested,
    )
    assigned_slot.is_occupied = True
    assigned_slot.save()

    ev_session = None
    if vehicle.is_ev and (vehicle.ev_charging_requested or assigned_slot.is_ev_bay):
        ev_session = EVChargingSession.objects.create(
            vehicle=vehicle,
            slot=assigned_slot,
            status='Charging',
            start_time=vehicle.entry_time,
            rate_per_kwh=settings.ev_rate_per_kwh,
            energy_kwh=0.00,
            total_cost=0.00,
        )

    return vehicle, ev_session


@require_role(['operator'])
def add_vehicle(request):
    """
    Handle vehicle check-in with Poka-Yoke RTO plate validation
    and smart automatic floor/bay allocation.
    """
    settings, _ = ProfileSettings.objects.get_or_create(id=1)
    if request.method == 'POST':
        form = VehicleCheckInForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            vehicle, _ = _register_vehicle_to_slot(
                license_plate=cd['license_plate'],
                vehicle_type=cd['vehicle_type'],
                is_ev=cd.get('is_ev', False),
                ev_charging_requested=cd.get('ev_charging_requested', False),
                entry_source='Manual',
                manual_slot=cd.get('slot'),
                settings=settings,
            )
            if not vehicle:
                messages.error(request, "Parking Lot is 100% FULL! No available bays on any floor.")
                return redirect('operator_terminal')

            messages.success(
                request,
                f"Vehicle {vehicle.license_plate} checked in! Allocated Bay: {vehicle.slot.slot_number} ({vehicle.slot.floor.name})."
            )
            return redirect('operator_terminal')
        else:
            for field, errors in form.errors.items():
                for err in errors:
                    messages.error(request, f"{err}")
            return redirect('operator_terminal')

    return redirect('operator_terminal')


@require_role(['operator'])
def edit_vehicle(request, vehicle_id):
    vehicle = get_object_or_404(Vehicle, id=vehicle_id)
    if request.method == 'POST':
        form = VehicleEditForm(request.POST, instance=vehicle)
        if form.is_valid():
            form.save()
            messages.success(request, f"Vehicle details for {vehicle.license_plate} updated successfully!")
            return redirect('operator_terminal')
    else:
        form = VehicleEditForm(instance=vehicle)
    return render(request, 'edit_vehicle.html', {'form': form, 'vehicle': vehicle})


@require_role(['operator'])
def delete_vehicle(request, vehicle_id):
    vehicle = get_object_or_404(Vehicle, id=vehicle_id)
    plate = vehicle.license_plate
    if vehicle.slot:
        vehicle.slot.is_occupied = False
        vehicle.slot.save()
    vehicle.delete()
    messages.warning(request, f"Record for vehicle {plate} was cancelled and purged.")
    return redirect('operator_terminal')


@require_role(['operator'])
def exit_vehicle(request, vehicle_id):
    """
    Executes vehicle checkout, releases the multi-floor slot,
    computes unified parking fee + EV charging power costs,
    and displays the printable digital invoice.
    """
    vehicle = get_object_or_404(Vehicle, id=vehicle_id, status='Parked')
    settings, _ = ProfileSettings.objects.get_or_create(id=1)

    fee = vehicle.calculate_fee(
        rate_per_hour=float(settings.hourly_rate),
        ev_rate_kwh=float(settings.ev_rate_per_kwh)
    )
    vehicle.save()

    messages.success(
        request,
        f"Checkout complete for {vehicle.license_plate}! Total billed: ₹{fee:.2f} "
        f"(Parking: ₹{vehicle.parking_fee:.2f} + EV Energy: ₹{vehicle.ev_charging_fee:.2f})."
    )
    return redirect('receipt_view', vehicle_id=vehicle.id)


@require_role(['operator', 'guard', 'manager'])
def receipt_view(request, vehicle_id):
    """
    Renders commercial 80mm thermal-style POS invoice / e-receipt
    for authorized enterprise staff (Operator, Guard, Manager, Admin).
    """
    vehicle = get_object_or_404(Vehicle, id=vehicle_id)
    settings, _ = ProfileSettings.objects.get_or_create(id=1)
    ev_session = getattr(vehicle, 'ev_session', None)

    context = {
        'vehicle': vehicle,
        'settings': settings,
        'ev_session': ev_session,
        'invoice_num': f"INV-{vehicle.id:06d}",
        'print_time': timezone.now(),
    }
    return render(request, 'receipt.html', context)


# ---------------------------------------------------------
# 3. SECURITY GUARD CONSOLE (/security/)
# ---------------------------------------------------------
@never_cache
@require_role(['guard'])
def security_console(request):
    """
    Dedicated enterprise workstation for on-duty security guards:
    - "Find My Car" Vehicle Locator, Bay Guidance & Live EV Battery Telemetry
    - Live Multi-Level Floor Vacancy Explorer
    - Simulated Ingress / Egress Barrier gate toggles
    - ANPR Gate Camera Feed & Security Incident logging
    """
    settings, _ = ProfileSettings.objects.get_or_create(id=1)
    incidents = SecurityIncident.objects.all()[:15]
    anpr_logs = ANPRGateLog.objects.select_related('vehicle', 'assigned_slot', 'assigned_slot__floor')[:10]
    floors = Floor.objects.all().prefetch_related('slots')

    barrier_entry = request.session.get('barrier_entry', 'CLOSED')
    barrier_exit = request.session.get('barrier_exit', 'CLOSED')

    # Unified Guard "Find Car" & Plate Scanner Lookup (supports ?plate_lookup=... or ?plate=...)
    plate_lookup = (request.GET.get('plate_lookup') or request.GET.get('plate') or '').strip()
    lookup_result = None
    if plate_lookup:
        clean = plate_lookup.replace("-", "").replace(" ", "").upper()
        active = [
            v for v in Vehicle.objects.filter(status='Parked').select_related('slot', 'slot__floor', 'ev_session')
            if v.license_plate.replace("-", "").replace(" ", "").upper() == clean
        ]
        if active:
            veh = active[0]
            lookup_result = {
                "status": "REGISTERED_ACTIVE",
                "vehicle": veh,
                "ev_session": getattr(veh, 'ev_session', None),
            }
        else:
            exited = [
                v for v in Vehicle.objects.filter(status='Exited').select_related('slot', 'slot__floor', 'ev_session').order_by('-exit_time')
                if v.license_plate.replace("-", "").replace(" ", "").upper() == clean
            ]
            if exited:
                veh = exited[0]
                lookup_result = {
                    "status": "EXITED_HISTORY",
                    "vehicle": veh,
                    "ev_session": getattr(veh, 'ev_session', None),
                }
            else:
                is_valid_rto, norm_plate, details = validate_and_normalize_plate(plate_lookup)
                lookup_result = {
                    "status": "UNKNOWN_VISITOR",
                    "is_valid_rto": is_valid_rto,
                    "norm_plate": norm_plate,
                    "details": details,
                }

    form = SecurityIncidentForm()
    if request.method == 'POST' and 'log_incident' in request.POST:
        form = SecurityIncidentForm(request.POST)
        if form.is_valid():
            inc = form.save()
            messages.success(request, f"Security Incident #{inc.id} ({inc.incident_type}) logged successfully.")
            return redirect('security_console')

    context = {
        'settings': settings,
        'incidents': incidents,
        'anpr_logs': anpr_logs,
        'floors': floors,
        'barrier_entry': barrier_entry,
        'barrier_exit': barrier_exit,
        'lookup_query': plate_lookup,
        'lookup_result': lookup_result,
        'form': form,
    }
    return render(request, 'security_console.html', context)


@require_role(['guard'])
def security_resolve_incident(request, incident_id):
    inc = get_object_or_404(SecurityIncident, id=incident_id)
    inc.is_resolved = True
    inc.save()
    messages.success(request, f"Incident #{inc.id} marked as resolved.")
    return redirect('security_console')


@require_role(['guard'])
def security_toggle_barrier(request, barrier_type):
    key = f'barrier_{barrier_type}'
    current = request.session.get(key, 'CLOSED')
    new_state = 'OPEN' if current == 'CLOSED' else 'CLOSED'
    request.session[key] = new_state
    messages.info(request, f"{barrier_type.upper()} Barrier gate override: Switched to {new_state}.")
    return redirect('security_console')


# ---------------------------------------------------------
# 5. OPERATIONS MANAGER CONSOLE (/manager/)
# ---------------------------------------------------------
@never_cache
@require_role(['manager'])
def manager_console(request):
    """
    Executive dashboard for Operations Managers:
    - Floor occupancy metrics & heatmaps
    - Revenue Breakdown (Parking vs EV Fast Charging)
    - Tariff Configuration Form
    - Fleet mix and turnover logs
    """
    settings, _ = ProfileSettings.objects.get_or_create(id=1)
    if request.method == 'POST' and 'update_tariffs' in request.POST:
        form = ProfileSettingsForm(request.POST, instance=settings)
        if form.is_valid():
            form.save()
            messages.success(request, "Commercial tariffs and facility configuration updated successfully!")
            return redirect('manager_console')
    else:
        form = ProfileSettingsForm(instance=settings)

    floors = Floor.objects.all().prefetch_related('slots')
    total_slots = ParkingSlot.objects.count()
    active_vehicles = Vehicle.objects.filter(status='Parked')
    occupied_count = active_vehicles.count()
    overall_occupancy = int((occupied_count / total_slots) * 100) if total_slots else 0

    exited_vehicles = Vehicle.objects.filter(status='Exited')
    gross_parking_rev = exited_vehicles.aggregate(Sum('parking_fee'))['parking_fee__sum'] or 0.00
    gross_ev_rev = exited_vehicles.aggregate(Sum('ev_charging_fee'))['ev_charging_fee__sum'] or 0.00
    total_gross_rev = gross_parking_rev + gross_ev_rev

    total_ev_energy = EVChargingSession.objects.aggregate(Sum('energy_kwh'))['energy_kwh__sum'] or 0.00
    active_ev_chargers = EVChargingSession.objects.filter(status='Charging').count()

    recent_exits = exited_vehicles.order_by('-exit_time')[:8]

    context = {
        'settings': settings,
        'form': form,
        'floors': floors,
        'total_slots': total_slots,
        'occupied_count': occupied_count,
        'overall_occupancy': overall_occupancy,
        'gross_parking_rev': gross_parking_rev,
        'gross_ev_rev': gross_ev_rev,
        'total_gross_rev': total_gross_rev,
        'total_ev_energy': total_ev_energy,
        'active_ev_chargers': active_ev_chargers,
        'recent_exits': recent_exits,
    }
    return render(request, 'manager_console.html', context)


# ---------------------------------------------------------
# 6. ADMIN / OWNER CONSOLE (/admin-console/)
# ---------------------------------------------------------
@never_cache
@require_role(['admin'])
def admin_console(request):
    """
    System administrator & owner portal:
    - User account management
    - Global system audit
    - Database health & reset tools
    """
    settings, _ = ProfileSettings.objects.get_or_create(id=1)
    users = User.objects.all().order_by('-is_superuser', '-is_staff', 'username')
    total_users = users.count()
    total_vehicles = Vehicle.objects.count()
    total_slots = ParkingSlot.objects.count()
    total_incidents = SecurityIncident.objects.count()

    context = {
        'settings': settings,
        'users': users,
        'total_users': total_users,
        'total_vehicles': total_vehicles,
        'total_slots': total_slots,
        'total_incidents': total_incidents,
    }
    return render(request, 'admin_console.html', context)


# ---------------------------------------------------------
# 7. PARKING HISTORY & AUDIT LOGS (/history/)
# ---------------------------------------------------------
@require_role(['admin', 'manager', 'operator'])
def parking_history(request):
    query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', 'all')
    floor_filter = request.GET.get('floor', 'all')

    vehicles = Vehicle.objects.all().select_related('slot', 'slot__floor', 'ev_session').order_by('-entry_time')

    if query:
        vehicles = vehicles.filter(
            Q(license_plate__icontains=query) | Q(vehicle_type__icontains=query)
        )
    if status_filter in ['Parked', 'Exited']:
        vehicles = vehicles.filter(status=status_filter)
    if floor_filter != 'all':
        vehicles = vehicles.filter(slot__floor__code=floor_filter)

    total_count = vehicles.count()
    total_revenue = vehicles.filter(status='Exited').aggregate(Sum('fee'))['fee__sum'] or 0.00
    floors = Floor.objects.all()

    context = {
        'vehicles': vehicles,
        'query': query,
        'status_filter': status_filter,
        'floor_filter': floor_filter,
        'floors': floors,
        'total_count': total_count,
        'total_revenue': total_revenue,
    }
    return render(request, 'history.html', context)


# ---------------------------------------------------------
# 8. PROFILE SETTINGS (/profile/)
# ---------------------------------------------------------
@require_role(['admin', 'manager'])
def profile_settings(request):
    settings, _ = ProfileSettings.objects.get_or_create(id=1)
    if request.method == 'POST':
        form = ProfileSettingsForm(request.POST, instance=settings)
        if form.is_valid():
            form.save()
            messages.success(request, "Commercial facility profile updated successfully!")
            return redirect('profile_settings')
    else:
        form = ProfileSettingsForm(instance=settings)
    return render(request, 'profile_settings.html', {'form': form, 'settings': settings})


# ---------------------------------------------------------
# 9. REAL-TIME POKA-YOKE RTO VALIDATION API (/api/validate-plate/)
# ---------------------------------------------------------
def api_validate_plate(request):
    """
    AJAX endpoint for instant Poka-Yoke license plate feedback in check-in modal.
    """
    raw_plate = request.GET.get('plate', '')
    is_valid, message_or_norm, details = validate_and_normalize_plate(raw_plate)
    return JsonResponse({
        'is_valid': is_valid,
        'message': message_or_norm,
        'normalized': message_or_norm if is_valid else None,
        'details': details
    })


@require_POST
@require_role(['operator', 'guard'])
def api_anpr_scan(request):
    """
    ANPR Gate Camera Scanner & Zero-Touch Auto-Registration API.
    Accepts either an uploaded image file ('image') or a webcam base64 frame ('image_base64'),
    runs OCR + Poka-Yoke RTO validation + duplicate prevention, and auto-registers the vehicle.
    """
    settings, _ = ProfileSettings.objects.get_or_create(id=1)
    uploaded_file = request.FILES.get('image')
    image_base64 = request.POST.get('image_base64', '')

    if not uploaded_file and not image_base64 and request.content_type == 'application/json':
        try:
            body = json.loads(request.body.decode('utf-8'))
            image_base64 = body.get('image_base64', '')
            vehicle_type_hint = body.get('vehicle_type', 'Auto')
            auto_register = bool(body.get('auto_register', True))
            ev_charging_req = bool(body.get('ev_charging', False))
            camera_id = body.get('camera_id', 'GATE-CAM-01')
        except Exception:
            return JsonResponse({'success': False, 'status': 'ERROR', 'message': 'Invalid JSON payload.'}, status=400)
    else:
        vehicle_type_hint = request.POST.get('vehicle_type', 'Auto')
        auto_register = request.POST.get('auto_register', 'true').lower() in ('1', 'true', 'yes', 'on')
        ev_charging_req = request.POST.get('ev_charging', 'false').lower() in ('1', 'true', 'yes', 'on')
        camera_id = request.POST.get('camera_id', 'GATE-CAM-01')

    try:
        pil_img, jpeg_bytes, ext = decode_image_input(uploaded_file=uploaded_file, image_base64=image_base64)
    except Exception as exc:
        return JsonResponse({'success': False, 'status': 'ERROR', 'message': f'Could not decode camera frame: {exc}'}, status=400)

    scan_res = scan_plate_from_image(pil_img)
    if not scan_res.get('ocr_available'):
        return JsonResponse({
            'success': False,
            'status': 'OCR_UNAVAILABLE',
            'message': scan_res.get('rto_message'),
        }, status=503)

    # Save audit snapshot onto ANPRGateLog
    log_entry = ANPRGateLog(
        camera_id=camera_id,
        raw_ocr_text=scan_res.get('raw_ocr_text', ''),
        detected_plate=scan_res.get('normalized_plate') or scan_res.get('candidate_plate', '')[:20],
        confidence=scan_res.get('confidence', 0.0),
    )
    snap_name = f"anpr_{timezone.now().strftime('%Y%m%d_%H%M%S_%f')}.{ext}"
    log_entry.captured_image.save(snap_name, ContentFile(jpeg_bytes), save=False)

    # 1. Poka-Yoke RTO Validation Failure
    if not scan_res.get('is_valid_rto'):
        log_entry.status = 'REJECTED_INVALID_RTO'
        log_entry.notes = scan_res.get('rto_message', 'Invalid or unreadable license plate.')
        log_entry.save()

        # Log security alert if an invalid RTO plate was actively detected at gate
        cand = scan_res.get('candidate_plate', '')
        if cand and len(cand) >= 6:
            SecurityIncident.objects.create(
                reporter=f"ANPR Camera ({camera_id})",
                incident_type='Unauthorized Parking',
                license_plate=cand[:20],
                severity='Medium',
                description=f"ANPR Gate #1 blocked vehicle frame ({cand}): {log_entry.notes}",
                is_resolved=False,
            )

        request.session['barrier_entry'] = 'CLOSED'
        return JsonResponse({
            'success': False,
            'status': 'REJECTED_INVALID_RTO',
            'message': log_entry.notes,
            'raw_ocr_text': log_entry.raw_ocr_text,
            'candidate_plate': cand,
            'confidence': float(log_entry.confidence),
            'barrier_entry': 'CLOSED',
            'snapshot_url': log_entry.captured_image.url if log_entry.captured_image else '',
            'log_id': log_entry.id,
        })

    normalized_plate = scan_res['normalized_plate']
    details = scan_res.get('details', {})

    # 2. Duplicate Active Check-In Guard
    existing_parked = Vehicle.objects.filter(status='Parked', license_plate=normalized_plate).select_related('slot', 'slot__floor').first()
    if existing_parked:
        log_entry.status = 'DUPLICATE_BLOCKED'
        log_entry.vehicle = existing_parked
        log_entry.assigned_slot = existing_parked.slot
        bay_info = existing_parked.slot.slot_number if existing_parked.slot else 'Unassigned'
        log_entry.notes = f"Duplicate scan blocked: {normalized_plate} is already parked in Bay {bay_info}."
        log_entry.save()

        return JsonResponse({
            'success': False,
            'status': 'DUPLICATE_BLOCKED',
            'message': log_entry.notes,
            'normalized_plate': normalized_plate,
            'existing_bay': bay_info,
            'raw_ocr_text': log_entry.raw_ocr_text,
            'confidence': float(log_entry.confidence),
            'barrier_entry': request.session.get('barrier_entry', 'CLOSED'),
            'snapshot_url': log_entry.captured_image.url if log_entry.captured_image else '',
            'log_id': log_entry.id,
        })

    # 3. Scan & Review mode (pre-fills check-in without saving Vehicle yet)
    if not auto_register:
        log_entry.status = 'MANUAL_REVIEW'
        log_entry.notes = f"Scanned {normalized_plate} ({details.get('state_name', '')}) awaiting operator confirmation."
        log_entry.save()
        return JsonResponse({
            'success': True,
            'status': 'MANUAL_REVIEW',
            'message': f"Plate {normalized_plate} verified. Ready for operator confirmation.",
            'normalized_plate': normalized_plate,
            'details': details,
            'raw_ocr_text': log_entry.raw_ocr_text,
            'confidence': float(log_entry.confidence),
            'snapshot_url': log_entry.captured_image.url if log_entry.captured_image else '',
            'log_id': log_entry.id,
        })

    # 4. Zero-Touch Auto-Registration
    series = details.get('series', '')
    inferred_ev = ev_charging_req or ('Electric' in vehicle_type_hint) or (vehicle_type_hint == 'Auto' and series == 'EV')
    resolved_type = 'Electric Vehicle (EV)' if inferred_ev else ('Sedan' if vehicle_type_hint == 'Auto' else vehicle_type_hint)

    vehicle, _ = _register_vehicle_to_slot(
        license_plate=normalized_plate,
        vehicle_type=resolved_type,
        is_ev=inferred_ev,
        ev_charging_requested=ev_charging_req or (inferred_ev and series == 'EV'),
        entry_source='ANPR',
        settings=settings,
    )

    if not vehicle:
        log_entry.status = 'MANUAL_REVIEW'
        log_entry.notes = f"Valid plate {normalized_plate} detected, but facility is 100% full."
        log_entry.save()
        request.session['barrier_entry'] = 'CLOSED'
        return JsonResponse({
            'success': False,
            'status': 'LOT_FULL',
            'message': f"Parking lot is 100% FULL! Cannot allocate bay for {normalized_plate}.",
            'normalized_plate': normalized_plate,
            'barrier_entry': 'CLOSED',
            'snapshot_url': log_entry.captured_image.url if log_entry.captured_image else '',
        })

    log_entry.status = 'AUTO_REGISTERED'
    log_entry.vehicle = vehicle
    log_entry.assigned_slot = vehicle.slot
    log_entry.notes = f"Auto-registered {normalized_plate} ({resolved_type}) to Bay {vehicle.slot.slot_number} ({vehicle.slot.floor.code})."
    log_entry.save()

    request.session['barrier_entry'] = 'OPEN'

    return JsonResponse({
        'success': True,
        'status': 'AUTO_REGISTERED',
        'message': f"Camera Auto-Registered {vehicle.license_plate} -> Bay {vehicle.slot.slot_number} ({vehicle.slot.floor.name}). Entry Barrier OPEN!",
        'vehicle_id': vehicle.id,
        'normalized_plate': vehicle.license_plate,
        'vehicle_type': vehicle.vehicle_type,
        'is_ev': vehicle.is_ev,
        'slot_number': vehicle.slot.slot_number,
        'floor_code': vehicle.slot.floor.code,
        'floor_name': vehicle.slot.floor.name,
        'details': details,
        'raw_ocr_text': log_entry.raw_ocr_text,
        'confidence': float(log_entry.confidence),
        'barrier_entry': 'OPEN',
        'snapshot_url': log_entry.captured_image.url if log_entry.captured_image else '',
        'log_id': log_entry.id,
    })


@require_role(['operator', 'guard'])
def api_anpr_sample_frame(request):
    """Generates a realistic synthetic gate camera frame (JPEG) for live ANPR testing."""
    plate = request.GET.get('plate', 'UK-04-TA-7788')
    is_ev = request.GET.get('ev', '0') in ('1', 'true', 'yes')
    img_bytes = generate_demo_plate_image(plate, is_ev=is_ev)
    return HttpResponse(img_bytes, content_type='image/jpeg')


@require_role(['admin'])
def api_reset_seed(request):
    """Admin tool to re-seed demo data."""
    from seed_multi_floor import seed
    seed()
    messages.success(request, "System database successfully re-seeded with commercial demo data!")
    return redirect('admin_console')

import os
import logging
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Form, HTTPException, Depends, Header, File, UploadFile
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from starlette.requests import Request
from fastapi.middleware.cors import CORSMiddleware

from services.calculator import process_booking
from services.sheets_engine import append_booking
from services.sheets_engine import upload_photo_to_drive
from services.sheets_engine import get_all_bookings
from services.sheets_engine import get_agent_payroll
from services.sheets_engine import update_agent_payroll_status
from services.sheets_engine import get_caretaker_ledger
from services.sheets_engine import update_caretaker_ledger_status
from services.sheets_engine import get_analytics
from services.sheets_engine import update_booking
from services.sheets_engine import delete_booking, cancel_booking
from services.sheets_engine import get_attendance
from services.sheets_engine import check_in_attendance
from services.sheets_engine import update_attendance_status
import json
from typing import Optional


app = FastAPI()
base_dir = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(base_dir))

# configure basic logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

ALLOWED_UNITS = {"1931", "1127", "1228", "1230"}
ALLOWED_PAYMENT_METHODS = {"Cash", "GCash", "BDO", "Bank Transfer", "PayMaya", "Ate Czarina", "Ate Tess", "Other"}
ALLOWED_BALANCE_PAYMENT_METHODS = {"GCash", "BDO", "Ate Czarina", "Ate Tess"}


def _normalize_payment_name(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    mapping = {
        "czarina": "Ate Czarina",
        "ate czarina": "Ate Czarina",
        "tess": "Ate Tess",
        "ate tess": "Ate Tess",
        "bdo": "BDO",
        "gcash": "GCash",
        "cash": "Cash",
        "bank": "Bank",
        "bank transfer": "Bank Transfer",
    }
    return mapping.get(text.lower(), text)

# Add CORS middleware to allow browser requests from localhost/127.0.0.1 during development
app.add_middleware(
    CORSMiddleware,
    # For local development allow all origins to avoid CORS issues in varied browser environments
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

security = HTTPBasic()


def authenticate(credentials: HTTPBasicCredentials = Depends(security)):
    expected_username = os.getenv("ADMIN_USERNAME", "admin")
    expected_password = os.getenv("ADMIN_PASSWORD", "admin")

    if credentials.username != expected_username or credentials.password != expected_password:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Basic"},
        )

    return credentials


def _load_employee_keys() -> dict:
    """Load employee API keys mapping from employee_keys.json or EMPLOYEE_KEYS env var.

    File format (employee_keys.json): {"key1":"Alice", "key2":"Bob"}
    Env format (EMPLOYEE_KEYS): key1:Alice,key2:Bob
    """
    import os
    keys = {}
    try:
        path = os.path.join(Path(__file__).resolve().parent, 'employee_keys.json')
        if os.path.exists(path):
            with open(path, 'r') as f:
                keys = json.load(f)
                return keys or {}
    except Exception:
        logger.exception('failed loading employee_keys.json')

    env = os.getenv('EMPLOYEE_KEYS')
    if env:
        try:
            for part in env.split(','):
                if not part.strip():
                    continue
                k, _, name = part.partition(':')
                keys[k.strip()] = name.strip() or k.strip()
        except Exception:
            logger.exception('failed parsing EMPLOYEE_KEYS')

    return keys


def _load_agents() -> dict:
    """Load booking-agent login credentials from AGENT_ACCOUNTS or agents.json."""
    env_json = os.getenv("AGENT_ACCOUNTS")
    if env_json:
        try:
            parsed = json.loads(env_json)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            logger.exception("failed parsing AGENT_ACCOUNTS")

    agents = {}
    try:
        path = os.path.join(Path(__file__).resolve().parent, 'agents.json')
        if os.path.exists(path):
            with open(path, 'r') as f:
                agents = json.load(f)
    except Exception:
        logger.exception('failed loading agents.json')
    return agents or {}


def get_actor(x_api_key: Optional[str] = Header(None), credentials: Optional[HTTPBasicCredentials] = Depends(security)):
    """Dependency to determine caller: admin (Basic auth), agent (Basic auth), or employee (X-API-Key).

    Returns a dict with keys: type ('admin'|'employee'), name, identifier
    """
    # Try API key first
    keys = _load_employee_keys()
    if x_api_key:
        name = keys.get(x_api_key)
        if name:
            return {"type": "employee", "name": name, "key": x_api_key}
        raise HTTPException(status_code=401, detail="Invalid API key")

    # Try admin Basic auth
    try:
        auth = authenticate(credentials)
        return {"type": "admin", "name": auth.username}
    except Exception:
        pass

    # Fall back to per-agent Basic auth credentials
    if credentials:
        agents = _load_agents()
        agent = agents.get(credentials.username)
        if agent and agent.get("password") == credentials.password:
            return {"type": "employee", "name": agent.get("name", credentials.username), "is_agent": True}

    raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Basic"})


def validate_booking_input(data: dict) -> dict:
    unit_id = str(data.get("unit_id", "")).strip()
    if unit_id not in ALLOWED_UNITS:
        raise ValueError("unit_id must be one of the approved lakeview staycation units")

    try:
        check_in = datetime.strptime(data["check_in"], "%Y-%m-%d").date()
        check_out = datetime.strptime(data["check_out"], "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError("Dates must be in YYYY-MM-DD format") from exc

    if check_out <= check_in:
        raise ValueError("check_out must be after check_in")

    amount = float(data["amount"])
    parking_fee = float(data.get("parking_fee", 0) or 0)
    if amount < 0 or parking_fee < 0:
        raise ValueError("amount and parking_fee must be non-negative")

    reservation_fee = float(data.get("reservation_fee", 0) or 0)
    if reservation_fee < 0:
        raise ValueError("reservation_fee must be non-negative")

    payment_method = _normalize_payment_name(data.get("payment_method", ""))
    if payment_method and payment_method not in ALLOWED_PAYMENT_METHODS:
        raise ValueError(f"payment_method must be one of {sorted(ALLOWED_PAYMENT_METHODS)}")

    agent_name = str(data.get("agent_name", "")).strip()
    if len(agent_name) > 100:
        raise ValueError("agent_name is too long")

    balance = data.get("balance")
    balance = float(balance) if balance not in (None, "") else None

    guest_name = str(data.get("guest_name", "")).strip()
    if len(guest_name) > 150:
        raise ValueError("guest_name is too long")

    contact_number = str(data.get("contact_number", "")).strip()
    if len(contact_number) > 30:
        raise ValueError("contact_number is too long")

    pax = data.get("pax")
    pax = int(pax) if pax not in (None, "") else None
    if pax is not None and pax < 1:
        raise ValueError("pax must be at least 1")

    notes = str(data.get("notes", "")).strip()
    if len(notes) > 1000:
        raise ValueError("notes is too long")

    car_plate_no = str(data.get("car_plate_no", "")).strip()
    car_model = str(data.get("car_model", "")).strip()
    car_color = str(data.get("car_color", "")).strip()
    vehicle_type = str(data.get("vehicle_type", "")).strip()
    try:
        vehicle_count = int(data.get("vehicle_count") or (1 if vehicle_type == "Motorcycle" else 0))
    except (TypeError, ValueError):
        vehicle_count = 0

    if parking_fee <= 0:
        vehicle_type = ""
        vehicle_count = 0
    elif vehicle_type not in ("Car", "Motorcycle"):
        raise ValueError("vehicle_type must be Car or Motorcycle when parking is availed")

    if vehicle_type == "Motorcycle":
        if vehicle_count < 1 or vehicle_count > 3:
            raise ValueError("Motorcycle quantity must be between 1 and 3")
        car_plate_no = car_model = car_color = ""
    elif vehicle_type == "Car":
        vehicle_count = 1
        if not (car_plate_no and car_model and car_color):
            raise ValueError("car_plate_no, car_model, and car_color are required for car parking")

    return {
        "unit_id": unit_id,
        "check_in": data["check_in"],
        "check_out": data["check_out"],
        "amount": amount,
        "parking_fee": parking_fee,
        "agent_name": agent_name,
        "reservation_fee": reservation_fee,
        "payment_method": payment_method,
        "balance": balance,
        "guest_name": guest_name,
        "contact_number": contact_number,
        "pax": pax,
        "notes": notes,
        "car_plate_no": car_plate_no,
        "car_model": car_model,
        "car_color": car_color,
        "vehicle_type": vehicle_type,
        "vehicle_count": vehicle_count,
    }


def _check_parking_conflict(check_in: str, check_out: str, exclude_booking_id: Optional[str] = None, vehicle_type: str = "", vehicle_count: int = 1) -> bool:
    """Check the parking slot. Cars reserve the full slot; motorcycles share capacity up to 3."""
    try:
        new_in = datetime.strptime(check_in, "%Y-%m-%d").date()
        new_out = datetime.strptime(check_out, "%Y-%m-%d").date()
    except ValueError:
        return False

    try:
        bookings = get_all_bookings()
    except Exception:
        logger.exception('failed to check parking conflicts')
        return False

    overlapping_motorcycles = 0
    for b in bookings:
        if exclude_booking_id and str(b.get("booking_id")) == str(exclude_booking_id):
            continue
        if str(b.get("status", "")).strip().lower() == "cancelled":
            continue
        try:
            if float(b.get("parking_fee") or 0) <= 0:
                continue
            existing_in = datetime.strptime(str(b.get("check_in")), "%Y-%m-%d").date()
            existing_out = datetime.strptime(str(b.get("check_out")), "%Y-%m-%d").date()
        except (ValueError, TypeError):
            continue
        if not (existing_in < new_out and existing_out > new_in):
            continue

        existing_type = str(b.get("vehicle_type", "")).strip()
        if existing_type not in ("Car", "Motorcycle"):
            existing_type = "Car"
        if vehicle_type == "Car" or existing_type == "Car":
            return True
        if existing_type == "Motorcycle":
            try:
                overlapping_motorcycles += int(b.get("vehicle_count") or 1)
            except (TypeError, ValueError):
                overlapping_motorcycles += 1

    if vehicle_type == "Motorcycle":
        return overlapping_motorcycles + vehicle_count > 3
    return False


def _check_unit_booking_conflict(unit_id: str, check_in: str, check_out: str, exclude_booking_id: Optional[str] = None) -> bool:
    """Return True when another active booking overlaps this unit's stay dates."""
    try:
        new_in = datetime.strptime(check_in, "%Y-%m-%d").date()
        new_out = datetime.strptime(check_out, "%Y-%m-%d").date()
    except ValueError:
        return False

    try:
        bookings = get_all_bookings()
    except Exception:
        logger.exception("failed to check unit booking conflicts")
        return False

    for booking in bookings:
        if exclude_booking_id and str(booking.get("booking_id")) == str(exclude_booking_id):
            continue
        if str(booking.get("status", "")).strip().lower() == "cancelled":
            continue
        if str(booking.get("unit_id", "")).strip() != str(unit_id).strip():
            continue
        try:
            existing_in = datetime.strptime(str(booking.get("check_in", "")), "%Y-%m-%d").date()
            existing_out = datetime.strptime(str(booking.get("check_out", "")), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        if existing_in < new_out and existing_out > new_in:
            return True
    return False


@app.get("/")
def home(request: Request):
    # pass allowed units to the template for the calendar dropdown
    try:
        units = sorted(list(ALLOWED_UNITS))
    except Exception:
        units = []
    return templates.TemplateResponse(request=request, name="index.html", context={"allowed_units": units})


@app.get("/api/bookings")
def list_bookings(unit: str | None = None):
    try:
        logger.info(f"list_bookings called unit={unit}")
        records = get_all_bookings(unit_id=unit)
        return JSONResponse(status_code=200, content={"bookings": records}, headers={"Access-Control-Allow-Origin": "*"})
    except (FileNotFoundError, RuntimeError) as exc:
        logger.error("Calendar unavailable due to Google Sheets configuration: %s", exc)
        return JSONResponse(status_code=503, content={"bookings": [], "error": "calendar configuration unavailable", "detail": str(exc)}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception:
        logger.exception("list_bookings failed")
        return JSONResponse(status_code=503, content={"bookings": [], "error": "calendar temporarily unavailable"}, headers={"Access-Control-Allow-Origin": "*"})


@app.get("/health")
def health():
    return JSONResponse(status_code=200, content={"status": "ok"}, headers={"Access-Control-Allow-Origin": "*"})


@app.get("/api/whoami")
def whoami(actor: dict = Depends(get_actor)):
    return JSONResponse(status_code=200, content={"type": actor.get("type"), "name": actor.get("name"), "is_agent": bool(actor.get("is_agent"))}, headers={"Access-Control-Allow-Origin": "*"})


@app.get("/whoami")
def whoami_alias(actor: dict = Depends(get_actor)):
    return JSONResponse(status_code=200, content={"type": actor.get("type"), "name": actor.get("name"), "is_agent": bool(actor.get("is_agent"))}, headers={"Access-Control-Allow-Origin": "*"})


@app.post("/api/change_password")
def change_password(
    current_password: str = Form(...),
    new_password: str = Form(...),
    credentials: Optional[HTTPBasicCredentials] = Depends(security),
):
    # Only agents stored in agents.json (Basic-auth logins) can self-service their password here;
    # the admin password is managed via the ADMIN_PASSWORD environment variable, not this file.
    if not credentials:
        raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Basic"})

    if credentials.username == os.getenv("ADMIN_USERNAME", "admin"):
        raise HTTPException(status_code=400, detail="Admin password is managed via environment variables and cannot be changed here")

    agents = _load_agents()
    agent = agents.get(credentials.username)
    if not agent or agent.get("password") != credentials.password or credentials.password != current_password:
        raise HTTPException(status_code=401, detail="Current password is incorrect")

    if len(new_password) < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 characters")

    agent["password"] = new_password
    agents[credentials.username] = agent
    try:
        path = os.path.join(Path(__file__).resolve().parent, 'agents.json')
        with open(path, 'w') as f:
            json.dump(agents, f, indent=2)
    except Exception:
        logger.exception('failed saving agents.json')
        raise HTTPException(status_code=500, detail="Failed to save new password")

    return JSONResponse(status_code=200, content={"message": "Password updated"}, headers={"Access-Control-Allow-Origin": "*"})


PAYROLL_STATUSES = {"Pending", "Sent"}


@app.post("/api/agent_payroll/update_status")
def agent_payroll_update_status(
    booking_ids: str = Form(...),
    status: str = Form(...),
    actor: dict = Depends(get_actor),
):
    if actor.get('type') != 'admin':
        raise HTTPException(status_code=403, detail="forbidden: admin only")
    status = status.strip()
    if status not in PAYROLL_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {sorted(PAYROLL_STATUSES)}")
    ids = [b.strip() for b in booking_ids.split(",") if b.strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="booking_ids is required")
    try:
        updated = update_agent_payroll_status(ids, status)
        return JSONResponse(status_code=200, content={"updated": updated}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception:
        logger.exception('agent_payroll_update_status failed')
        raise HTTPException(status_code=500, detail="internal server error")


@app.get("/api/agent_payroll")
def agent_payroll(actor: dict = Depends(get_actor)):
    # admin sees everyone; a booking agent may only see rows matching their own name
    if actor.get('type') != 'admin' and not actor.get('is_agent'):
        raise HTTPException(status_code=403, detail="forbidden: admin only")
    try:
        rows = get_agent_payroll()
        if actor.get('type') != 'admin' and actor.get('is_agent'):
            own_name = str(actor.get('name', '')).strip().lower()
            rows = [r for r in rows if str(r.get('agent_name', '')).strip().lower() == own_name]
        return JSONResponse(status_code=200, content={"payroll": rows}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception:
        logger.exception('agent_payroll failed')
        return JSONResponse(status_code=500, content={"payroll": [], "error": "internal server error"}, headers={"Access-Control-Allow-Origin": "*"})


@app.get("/api/caretaker_ledger")
def caretaker_ledger(actor: dict = Depends(get_actor)):
    # only admin is allowed to view caretaker ledger
    if actor.get('type') != 'admin':
        raise HTTPException(status_code=403, detail="forbidden: admin only")
    try:
        rows = get_caretaker_ledger()
        return JSONResponse(status_code=200, content={"caretaker_ledger": rows}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception:
        logger.exception('caretaker_ledger failed')
        return JSONResponse(status_code=500, content={"caretaker_ledger": [], "error": "internal server error"}, headers={"Access-Control-Allow-Origin": "*"})


CARETAKER_LEDGER_STATUSES = {"Pending", "Fully Paid", "Cancelled"}


@app.post("/api/caretaker_ledger/update_status")
def caretaker_ledger_update_status(
    booking_ids: str = Form(...),
    status: str = Form(...),
    actor: dict = Depends(get_actor),
):
    if actor.get('type') != 'admin':
        raise HTTPException(status_code=403, detail="forbidden: admin only")
    status = status.strip()
    if status not in CARETAKER_LEDGER_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {sorted(CARETAKER_LEDGER_STATUSES)}")
    ids = [b.strip() for b in booking_ids.split(",") if b.strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="booking_ids is required")
    try:
        updated = update_caretaker_ledger_status(ids, status)
        return JSONResponse(status_code=200, content={"updated": updated}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception:
        logger.exception('caretaker_ledger_update_status failed')
        raise HTTPException(status_code=500, detail="internal server error")


@app.get("/api/analytics")
def analytics(actor: dict = Depends(get_actor)):
    # admin-only analytics
    if actor.get('type') != 'admin':
        raise HTTPException(status_code=403, detail="forbidden: admin only")
    try:
        data = get_analytics()
        return JSONResponse(status_code=200, content={"analytics": data}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception:
        logger.exception('analytics failed')
        return JSONResponse(status_code=500, content={"analytics": {}, "error": "internal server error"}, headers={"Access-Control-Allow-Origin": "*"})


def _build_booking_result(validated_data: dict) -> dict:
    """Compute derived fields (nights, commission, caretaker fee, balance, etc.) shared by create/update."""
    booking_result = process_booking(validated_data)

    booking_result["amount"] = validated_data["amount"]
    booking_result["parking_fee"] = validated_data["parking_fee"]
    booking_result["gross_revenue"] = validated_data["amount"] + validated_data["parking_fee"]
    booking_result["owner_net"] = booking_result.get("owner_net_profit", 0)
    booking_result["agent_name"] = validated_data["agent_name"]
    booking_result["reservation_fee"] = validated_data["reservation_fee"]
    booking_result["payment_method"] = validated_data["payment_method"]
    # allow the agent to override the computed balance (e.g. partial payments already settled)
    computed_balance = booking_result["gross_revenue"] - validated_data["reservation_fee"]
    booking_result["balance"] = validated_data["balance"] if validated_data["balance"] is not None else computed_balance
    booking_result["guest_name"] = validated_data.get("guest_name", "")
    booking_result["contact_number"] = validated_data.get("contact_number", "")
    booking_result["pax"] = validated_data.get("pax")
    booking_result["notes"] = validated_data.get("notes", "")
    booking_result["car_plate_no"] = validated_data.get("car_plate_no", "")
    booking_result["car_model"] = validated_data.get("car_model", "")
    booking_result["car_color"] = validated_data.get("car_color", "")
    booking_result["vehicle_type"] = validated_data.get("vehicle_type", "")
    booking_result["vehicle_count"] = validated_data.get("vehicle_count", 0)
    return booking_result


def _maybe_mark_fully_paid(booking_result: dict) -> None:
    """Keep status in sync with the remaining balance: 'Fully Paid' once it reaches zero,
    reverted back to 'Pending' if a correction (e.g. paid_balance set back to 0) reopens a balance."""
    try:
        balance_value = float(booking_result.get("balance") or 0)
    except (TypeError, ValueError):
        return
    booking_result["status"] = "Fully Paid" if balance_value <= 0 else "Pending"


@app.post("/api/bookings/create")
def create_booking(
    unit_id: str = Form(...),
    check_in: str = Form(...),
    check_out: str = Form(...),
    amount: float = Form(...),
    parking_fee: Optional[str] = Form(None),
    agent_name: str = Form(""),
    reservation_fee: Optional[str] = Form(None),
    payment_method: str = Form(""),
    balance: Optional[str] = Form(None),
    guest_name: str = Form(""),
    contact_number: str = Form(""),
    pax: Optional[str] = Form(None),
    notes: str = Form(""),
    car_plate_no: str = Form(""),
    car_model: str = Form(""),
    car_color: str = Form(""),
    vehicle_type: str = Form(""),
    vehicle_count: Optional[str] = Form(None),
    photo: Optional[UploadFile] = File(None),
    actor: dict = Depends(get_actor),
):
    try:
        validated_data = validate_booking_input(
            {
                "unit_id": unit_id,
                "check_in": check_in,
                "check_out": check_out,
                "amount": amount,
                "parking_fee": parking_fee,
                "agent_name": agent_name,
                "reservation_fee": reservation_fee,
                "payment_method": payment_method,
                "balance": balance,
                "guest_name": guest_name,
                "contact_number": contact_number,
                "pax": pax,
                "notes": notes,
                "car_plate_no": car_plate_no,
                "car_model": car_model,
                "car_color": car_color,
                "vehicle_type": vehicle_type,
                "vehicle_count": vehicle_count,
            }
        )
        if validated_data["parking_fee"] > 0:
            parking_error = _parking_conflict_detail(
                validated_data["check_in"],
                validated_data["check_out"],
                None,
                validated_data["vehicle_type"],
                validated_data["vehicle_count"],
            )
            if parking_error:
                raise HTTPException(status_code=400, detail=parking_error)
        if _check_unit_booking_conflict(
            validated_data["unit_id"],
            validated_data["check_in"],
            validated_data["check_out"],
        ):
            raise HTTPException(status_code=400, detail=f"Unit {validated_data['unit_id']} is already booked for the selected dates")
        booking_result = _build_booking_result(validated_data)
        booking_result["status"] = "Pending"
        _maybe_mark_fully_paid(booking_result)
        booking_result["created_at"] = datetime.utcnow().isoformat()
        # record who created this booking (employee key or admin username)
        if actor.get('type') == 'employee':
            booking_result['created_by'] = actor.get('name')
            booking_result['created_by_key'] = actor.get('key')
        else:
            booking_result['created_by'] = actor.get('name')

        photo_warning = None
        if photo is not None and photo.filename:
            try:
                file_bytes = photo.file.read()
                if file_bytes:
                    booking_result["photo_link"] = upload_photo_to_drive(file_bytes, photo.filename, photo.content_type)
            except Exception:
                logger.exception('failed to upload booking photo')
                photo_warning = "Booking was created, but the photo could not be uploaded to Google Drive."

        append_booking(booking_result)

        response_content = {
            "message": "Booking created successfully",
            "booking": booking_result,
        }
        if photo_warning:
            response_content["warning"] = photo_warning

        return JSONResponse(
            status_code=201,
            content=response_content,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Booking could not be created") from exc


@app.post("/api/bookings/update")
def update_booking_endpoint(
    booking_id: str = Form(...),
    unit_id: str = Form(...),
    check_in: str = Form(...),
    check_out: str = Form(...),
    amount: float = Form(...),
    parking_fee: Optional[str] = Form(None),
    agent_name: str = Form(""),
    reservation_fee: Optional[str] = Form(None),
    payment_method: str = Form(""),
    balance: Optional[str] = Form(None),
    balance_payment_method: Optional[str] = Form(None),
    paid_balance: Optional[str] = Form(None),
    status: Optional[str] = Form(None),
    guest_name: str = Form(""),
    contact_number: str = Form(""),
    pax: Optional[str] = Form(None),
    notes: str = Form(""),
    car_plate_no: str = Form(""),
    car_model: str = Form(""),
    car_color: str = Form(""),
    vehicle_type: str = Form(""),
    vehicle_count: Optional[str] = Form(None),
    photo: Optional[UploadFile] = File(None),
    actor: dict = Depends(get_actor),
):
    booking_id = booking_id.strip()
    if not booking_id:
        raise HTTPException(status_code=400, detail="booking_id is required")
    balance_payment_method = _normalize_payment_name(balance_payment_method or "")
    if balance_payment_method and balance_payment_method not in ALLOWED_BALANCE_PAYMENT_METHODS:
        raise HTTPException(
            status_code=400,
            detail=f"balance_payment_method must be one of {sorted(ALLOWED_BALANCE_PAYMENT_METHODS)}",
        )
    if paid_balance not in (None, ""):
        try:
            paid_balance = float(paid_balance)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="paid_balance must be a number") from exc
    else:
        paid_balance = None
    try:
        validated_data = validate_booking_input(
            {
                "unit_id": unit_id,
                "check_in": check_in,
                "check_out": check_out,
                "amount": amount,
                "parking_fee": parking_fee,
                "agent_name": agent_name,
                "reservation_fee": reservation_fee,
                "payment_method": payment_method,
                "balance": balance,
                "guest_name": guest_name,
                "contact_number": contact_number,
                "pax": pax,
                "notes": notes,
                "car_plate_no": car_plate_no,
                "car_model": car_model,
                "car_color": car_color,
                "vehicle_type": vehicle_type,
                "vehicle_count": vehicle_count,
            }
        )
        if validated_data["parking_fee"] > 0 and _check_parking_conflict(
            validated_data["check_in"],
            validated_data["check_out"],
            exclude_booking_id=booking_id,
            vehicle_type=validated_data["vehicle_type"],
            vehicle_count=validated_data["vehicle_count"],
        ):
            raise HTTPException(status_code=400, detail="No parking capacity is available for the selected dates")
        if _check_unit_booking_conflict(
            validated_data["unit_id"],
            validated_data["check_in"],
            validated_data["check_out"],
            exclude_booking_id=booking_id,
        ):
            raise HTTPException(status_code=400, detail=f"Unit {validated_data['unit_id']} is already booked for the selected dates")
        booking_result = _build_booking_result(validated_data)
        booking_result["booking_id"] = booking_id
        try:
            existing = next((row for row in get_all_bookings() if str(row.get("booking_id")) == booking_id), None)
            if existing:
                booking_result["photo_link"] = existing.get("photo_link", "")
        except Exception:
            logger.exception("failed to load existing booking before update")

        if photo is not None and photo.filename:
            try:
                file_bytes = photo.file.read()
                if file_bytes:
                    booking_result["photo_link"] = upload_photo_to_drive(file_bytes, photo.filename, photo.content_type)
            except Exception:
                logger.exception("failed to upload replacement booking photo")
                raise HTTPException(status_code=400, detail="The booking photo could not be uploaded")

        booking_result["balance_payment_method"] = balance_payment_method
        booking_result["paid_balance"] = paid_balance if paid_balance is not None else 0
        # Recompute the outstanding balance from scratch (gross - reservation - paid so far)
        # instead of trusting the submitted/stale "balance" field, so that correcting
        # paid_balance back down (e.g. a mistaken "fully paid") reopens the balance again.
        if paid_balance is not None:
            remaining = booking_result["gross_revenue"] - validated_data["reservation_fee"] - paid_balance
            booking_result["balance"] = max(remaining, 0)
        # status is no longer edited from this form; preserve whatever is already on the sheet
        if status and status.strip():
            booking_result["status"] = status.strip()[:100]
        _maybe_mark_fully_paid(booking_result)

        updated = update_booking(booking_id, booking_result)
        if not updated:
            raise HTTPException(status_code=404, detail="Booking not found")

        return JSONResponse(
            status_code=200,
            content={"message": "Booking updated successfully", "booking": booking_result},
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception('update_booking failed')
        raise HTTPException(status_code=400, detail="Booking could not be updated") from exc


@app.post("/api/bookings/delete")
def delete_booking_endpoint(
    booking_id: str = Form(...),
    actor: dict = Depends(get_actor),
):
    booking_id = booking_id.strip()
    if not booking_id:
        raise HTTPException(status_code=400, detail="booking_id is required")
    try:
        deleted = delete_booking(booking_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Booking not found")
        return JSONResponse(
            status_code=200,
            content={"message": "Booking deleted successfully"},
            headers={"Access-Control-Allow-Origin": "*"},
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception('delete_booking failed')
        raise HTTPException(status_code=500, detail="internal server error")


@app.post("/api/bookings/cancel")
def cancel_booking_endpoint(
    booking_id: str = Form(...),
    actor: dict = Depends(get_actor),
):
    booking_id = booking_id.strip()
    if not booking_id:
        raise HTTPException(status_code=400, detail="booking_id is required")
    try:
        cancelled = cancel_booking(booking_id)
        if not cancelled:
            raise HTTPException(status_code=404, detail="Booking not found")
        return JSONResponse(
            status_code=200,
            content={"message": "Booking cancelled. Reservation fee is retained (non-refundable)."},
            headers={"Access-Control-Allow-Origin": "*"},
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception('cancel_booking failed')
        raise HTTPException(status_code=500, detail="internal server error")


def _parking_conflict_detail(check_in: str, check_out: str, exclude_booking_id: Optional[str], vehicle_type: str, vehicle_count: int) -> str:
    """Return a user-facing parking conflict message, or an empty string."""
    if not _check_parking_conflict(check_in, check_out, exclude_booking_id, vehicle_type, vehicle_count):
        return ""
    if vehicle_type == "Car":
        return f"Parking unavailable: only 1 car slot is available for {check_in} to {check_out}"
    if vehicle_type == "Motorcycle":
        return f"Parking unavailable: only 3 motorcycles are allowed for {check_in} to {check_out}"
    return f"Parking unavailable for {check_in} to {check_out}"


@app.post("/api/attendance/check_in")
def attendance_check_in(actor: dict = Depends(get_actor)):
    if actor.get("type") != "admin" and not actor.get("is_agent"):
        raise HTTPException(status_code=403, detail="forbidden: admin or agent only")
    if actor.get("type") == "admin":
        raise HTTPException(status_code=400, detail="Only agents can submit daily check-in")
    try:
        agent_name = str(actor.get("name", "")).strip()
        result = check_in_attendance(agent_name)
        message = "Attendance already checked in for today" if result.get("already_checked_in") else "Checked in successfully — ₱300 pending approval"
        return JSONResponse(status_code=200, content={"message": message, "attendance": result}, headers={"Access-Control-Allow-Origin": "*"})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.exception("attendance_check_in failed")
        raise HTTPException(status_code=500, detail="internal server error")


@app.get("/api/attendance")
def attendance(
    actor: dict = Depends(get_actor),
):
    try:
        rows = get_attendance()
        if actor.get("type") != "admin":
            if not actor.get("is_agent"):
                raise HTTPException(status_code=403, detail="forbidden")
            own_name = str(actor.get("name", "")).strip().lower()
            rows = [row for row in rows if str(row.get("agent_name", "")).strip().lower() == own_name]
        return JSONResponse(status_code=200, content={"attendance": rows}, headers={"Access-Control-Allow-Origin": "*"})
    except HTTPException:
        raise
    except Exception:
        logger.exception("attendance list failed")
        raise HTTPException(status_code=500, detail="internal server error")


@app.post("/api/attendance/update_status")
def attendance_update_status(
    attendance_rows: str = Form(...),
    status: str = Form(...),
    actor: dict = Depends(get_actor),
):
    if actor.get("type") != "admin":
        raise HTTPException(status_code=403, detail="forbidden: admin only")
    status = status.strip()
    if status not in {"Pending", "Approved", "Rejected"}:
        raise HTTPException(status_code=400, detail="status must be Pending, Approved, or Rejected")
    try:
        import json
        rows = json.loads(attendance_rows)
        if not isinstance(rows, list):
            raise ValueError("attendance_rows must be a JSON list")
        updated = update_attendance_status(rows, status)
        return JSONResponse(status_code=200, content={"updated": updated}, headers={"Access-Control-Allow-Origin": "*"})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        logger.exception("attendance status update failed")
        raise HTTPException(status_code=500, detail="internal server error")


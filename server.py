import os
import json
import requests
from flask import Flask, request, jsonify, redirect, make_response
from flask_cors import CORS

app = Flask(__name__)
CORS(
    app,
    resources={r"/api/*": {"origins": "*"}},
    allow_headers=["Content-Type", "Authorization"],
    methods=["GET", "POST", "OPTIONS"],
    supports_credentials=False
)


@app.after_request
def add_cors_headers(response):
    origin = request.headers.get("Origin")
    response.headers["Access-Control-Allow-Origin"] = origin if origin else "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


# ===================================================================
# 🔑 CONFIGURACIÓN SEGURA (COMPATIBLE CON TUS VARIABLES DE RAILWAY)
# ===================================================================
CLIENT_ID = os.getenv("MP_CLIENT_ID")
CLIENT_SECRET = os.getenv("MP_CLIENT_SECRET")
ACCESS_TOKEN = os.getenv("MP_ACCESS_TOKEN") or os.getenv("MP_CLIENT_SECRET")
BASE_URL = (os.getenv("BASE_URL") or os.getenv("APP_BASE_URL") or "https://mar-web.netlify.app").rstrip("/")
SERVER_URL = os.getenv("SERVER_URL", "https://mi-servidor-python-production.up.railway.app").rstrip("/")

REDIRECT_URI = f"{SERVER_URL}/api/auth/mercadopago/callback"
MARGIN_RATE = 0.025  # 2.5% Comisión MAR

sellers_db = {}


@app.route('/', methods=['GET'])
def health_check_root():
    return jsonify({
        "status": "online",
        "service": "Backend MAR activo",
        "mp_configured": bool(ACCESS_TOKEN),
        "base_url": BASE_URL
    }), 200


@app.route('/api/health', methods=['GET'])
def health_check_api():
    return jsonify({
        "status": "ok",
        "mp_configured": bool(ACCESS_TOKEN),
        "base_url": BASE_URL
    }), 200


# -------------------------------------------------------------------
# 1. ENDPOINT: VINCULACIÓN OAUTH (PLANTA DE PROCESAMIENTO)
# -------------------------------------------------------------------
@app.route('/api/auth/mercadopago/connect/<plant_id>', methods=['GET'])
def connect_mercadopago(plant_id):
    mp_auth_url = (
        f"https://auth.mercadopago.com.ar/authorization"
        f"?client_id={CLIENT_ID}"
        f"&response_type=code"
        f"&platform_id=mp"
        f"&state={plant_id}"
        f"&redirect_uri={REDIRECT_URI}"
    )
    return redirect(mp_auth_url)


@app.route('/api/auth/mercadopago/callback', methods=['GET'])
def mp_callback():
    code = request.args.get('code')
    plant_id = request.args.get('state')

    if not code:
        return jsonify({"error": "Código de autorización faltante"}), 400

    token_url = "https://api.mercadopago.com/oauth/token"
    payload = {
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI
    }

    response = requests.post(token_url, data=payload, timeout=15)
    data = response.json()

    if response.status_code == 200:
        sellers_db[plant_id] = {
            "access_token": data.get("access_token"),
            "collector_id": data.get("user_id"),
            "refresh_token": data.get("refresh_token")
        }
        return redirect(f"{BASE_URL}?mp_connected=true&plant={plant_id}")
    return jsonify({"error": "Error al conectar cuenta de Mercado Pago", "details": data}), 400


# -------------------------------------------------------------------
# 2. ENDPOINT: CREAR PREFERENCIA DE RESERVA (2.5% COMISIÓN MAR)
# -------------------------------------------------------------------
@app.route('/api/create-preference', methods=['POST', 'OPTIONS'])
def create_preference():
    if request.method == 'OPTIONS':
        return make_response('', 204)

    body = request.get_json(silent=True) or {}
    item_title = str(body.get('title', 'Reserva de Lote Pesquero')).strip() or 'Reserva de Lote Pesquero'
    customer_id = str(body.get('customer_id', body.get('cuit', ''))).strip()
    external_ref = body.get('external_reference', '')

    try:
        net_price = float(body.get('net_price', 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Monto neto inválido"}), 400

    expected_fee = round(net_price * MARGIN_RATE, 2)
    deposit_raw = body.get('deposit_amount')

    if deposit_raw is not None:
        try:
            deposit_amount = round(float(deposit_raw), 2)
            fee_amount = deposit_amount if abs(deposit_amount - expected_fee) <= 2 else expected_fee
        except (TypeError, ValueError):
            fee_amount = expected_fee
    else:
        fee_amount = expected_fee

    if fee_amount <= 0:
        return jsonify({"error": "Monto de reserva inválido"}), 400

    if not ACCESS_TOKEN:
        return jsonify({
            "error": "Configuración incompleta en Railway",
            "details": "Falta cargar MP_ACCESS_TOKEN en las variables de entorno."
        }), 500

    preference_data = {
        "items": [
            {
                "title": f"Seña / Reserva de Lote MAR (2.5%): {item_title}",
                "quantity": 1,
                "unit_price": fee_amount,
                "currency_id": "ARS"
            }
        ],
        "metadata": {
            "customer_id": customer_id,
            "net_price": net_price,
            "expected_fee": expected_fee
        },
        "back_urls": {
            "success": f"{BASE_URL}?payment=success",
            "failure": f"{BASE_URL}?payment=failure",
            "pending": f"{BASE_URL}?payment=pending"
        }
    }

    if BASE_URL.startswith("https://"):
        preference_data["auto_return"] = "approved"

    if external_ref:
        preference_data["external_reference"] = str(external_ref)

    headers = {
        "Authorization": f"Bearer {ACCESS_TOKEN}",
        "Content-Type": "application/json"
    }

    try:
        mp_res = requests.post(
            "https://api.mercadopago.com/checkout/preferences",
            headers=headers,
            data=json.dumps(preference_data),
            timeout=15
        )

        try:
            res_data = mp_res.json()
        except ValueError:
            res_data = {"raw_text": mp_res.text}

        if mp_res.status_code in [200, 201] and res_data.get("init_point"):
            return jsonify({
                "preference_id": res_data["id"],
                "init_point": res_data["init_point"],
                "fee_amount": fee_amount
            })
        return jsonify({
            "error": "Error al comunicar con la pasarela",
            "status_code": mp_res.status_code,
            "details": res_data
        }), 400

    except requests.RequestException as e:
        return jsonify({"error": "Error de conexión hacia Mercado Pago", "details": str(e)}), 502
    except Exception as e:
        return jsonify({"error": "Error de servidor interno", "details": str(e)}), 500


# -------------------------------------------------------------------
# 3. ENDPOINT: VERIFICAR PAGO REAL EN MERCADO PAGO ANTES DEL REMITO
# -------------------------------------------------------------------
@app.route('/api/verify-payment/<payment_id>', methods=['GET', 'OPTIONS'])
def verify_payment(payment_id):
    if request.method == 'OPTIONS':
        return make_response('', 204)

    if not payment_id or payment_id in ['null', 'undefined', 'None']:
        return jsonify({"approved": False, "error": "ID de pago inválido"}), 400

    headers = {
        "Authorization": f"Bearer {ACCESS_TOKEN}",
        "Content-Type": "application/json"
    }

    try:
        mp_res = requests.get(
            f"https://api.mercadopago.com/v1/payments/{payment_id}",
            headers=headers,
            timeout=10
        )
        if mp_res.status_code == 200:
            pay_data = mp_res.json()
            status = pay_data.get("status")
            return jsonify({
                "approved": status == "approved",
                "status": status,
                "payment_id": pay_data.get("id"),
                "transaction_amount": pay_data.get("transaction_amount"),
                "external_reference": pay_data.get("external_reference")
            }), 200
        return jsonify({
            "approved": False,
            "error": "Pago no encontrado en Mercado Pago",
            "details": mp_res.json()
        }), 400
    except Exception as e:
        return jsonify({"approved": False, "error": str(e)}), 500


if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    print(f"🚀 Servidor Backend MAR iniciado en el puerto {port}")
    app.run(host='0.0.0.0', port=port, debug=False)

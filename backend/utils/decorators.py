"""Decoradores reutilizables para autenticacion y permisos por modulo."""
from functools import wraps

import jwt as pyjwt
from flask import g, jsonify, request

from auth.jwt_handler import decode_token, session_status, touch_session
from db import connection
from utils import audit
from utils.accounts import clients_of, effective_permissions, find_user


METODOS_DE_LECTURA = ("GET", "HEAD", "OPTIONS")
# La demo cambia lo que quiera dentro de su sandbox, salvo cuentas y seguridad: esas filas las usa el inicio de sesion
# real y, apartadas por un sandbox, harian esperar a quien entra de verdad.
RUTAS_DE_CUENTA = ("/api/auth/", "/api/seguridad/", "/api/users")
SALIR = "/api/auth/logout"


def require_auth(f):
    """Valida el JWT y que la sesion siga activa (10 min desde la ultima accion)."""

    @wraps(f)
    def wrapper(*args, **kwargs):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return jsonify({"error": "Token requerido"}), 401

        token = auth_header.split(" ", 1)[1]
        try:
            payload = decode_token(token)
        except pyjwt.ExpiredSignatureError:
            return jsonify({"error": "Token expirado"}), 401
        except pyjwt.InvalidTokenError:
            return jsonify({"error": "Token inválido"}), 401

        estado = session_status(payload["jti"])
        if estado == "inactividad":
            return jsonify({"error": "Sesión expirada por inactividad"}), 401
        if estado != "activa":
            return jsonify({"error": "Tu sesión fue cerrada. Inicia sesión de nuevo."}), 401

        # El rol y el puesto salen de la base de datos, no del token: cambiarlos o dar de baja a
        # alguien surte efecto en su siguiente peticion, sin esperar a que venza su sesion.
        record = find_user(id=int(payload["sub"]))
        if record is None or record.get("disabled"):
            return jsonify({"error": "Usuario no encontrado"}), 401

        demo = None
        if record.get("mirror_of"):
            # Cuenta demo: ve todo como su cuenta principal y lo que cambia vive solo en su sandbox.
            demo = record["username"]
            if request.method not in METODOS_DE_LECTURA and request.path.startswith(RUTAS_DE_CUENTA) and request.path != SALIR:
                return jsonify({"error": "Cuenta demo: las cuentas y la seguridad no se cambian; lo demás sí, "
                                         "en tu espacio de prueba, y se borra al salir."}), 403
            record = find_user(id=record["mirror_of"])
            if record is None or record.get("disabled"):
                return jsonify({"error": "Usuario no encontrado"}), 401

        touch_session(payload["jti"])
        g.current_user = {
            "id": record["id"],
            "username": record["username"],
            "name": record["name"],
            "role": record["role"],
            "puesto": record.get("puesto"),
            "jti": payload["jti"],
            "demo": demo is not None,
        }
        if demo is None:
            return f(*args, **kwargs)
        g.current_user["demo_account"] = demo
        if request.path == SALIR:
            connection.descartar_sandbox(payload["jti"])
            return f(*args, **kwargs)
        with connection.sandbox(payload["jti"]):
            return f(*args, **kwargs)

    return wrapper


def acting_username():
    """(usuario, error): la cartera sobre la que opera la peticion.

    Un usuario opera la suya. El admin no tiene cartera propia: opera solo en nombre de un cliente
    (parametro `client` en la URL o en el cuerpo) y sin cliente valido se le rechaza.
    """
    user = g.current_user
    if user["role"] != "admin":
        return user["username"], None
    target = request.args.get("client") or (request.get_json(silent=True) or {}).get("client")
    client = find_user(username=target) if target else None
    if client is None or client["role"] != "usuario":
        return None, (jsonify({"error": "El administrador opera solo en nombre de un cliente"}), 403)
    return client["username"], None


def viewed_username():
    """(usuario, error): el cliente cuya cartera se consulta, para modulos de lectura y corte.

    El cliente ve la suya (con el permiso `portfolio`); el consultor la de un cliente que tenga asignado
    (con el permiso `consultor`); el admin la del cliente que indique en `client`.
    """
    user = g.current_user
    if user["role"] == "usuario":
        if not has_permission(user, "portfolio"):
            audit.record_denied(f"falta el permiso portfolio en {request.path}")
            return None, (jsonify({"error": "Permiso denegado"}), 403)
        return user["username"], None

    target = request.args.get("client") or (request.get_json(silent=True) or {}).get("client")
    if user["role"] == "consultor":
        return _cartera_de_consultor(user, target)

    client = find_user(username=target) if target else None
    if client is None or client["role"] != "usuario":
        return None, (jsonify({"error": "El administrador opera solo en nombre de un cliente"}), 403)
    return client["username"], None


def _cartera_de_consultor(user, target):
    if not has_permission(user, "consultor"):
        audit.record_denied(f"falta el permiso consultor en {request.path}")
        return None, (jsonify({"error": "Permiso denegado"}), 403)
    if not any(c["username"] == target for c in clients_of(user["username"])):
        audit.record_denied(f"cliente no asignado ({target}) en {request.path}")
        return None, (jsonify({"error": "Ese cliente no está asignado a tu cartera"}), 403)
    return target, None


def require_role(*roles):
    """Solo deja pasar a los roles dados. Va despues de require_auth."""

    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if g.current_user["role"] not in roles:
                audit.record_denied(f"rol {g.current_user['role']} no puede usar {request.path}")
                return jsonify({"error": "Permiso denegado"}), 403
            return f(*args, **kwargs)

        return wrapper

    return decorator


def is_granted(granted, perm):
    """'trading' concede el modulo completo y 'trading.bono' solo esa seccion.

    Pedir el modulo ('trading') pasa con cualquiera de sus secciones.
    Misma regla que frontend/src/utils/permissions.js.
    """
    module_id = perm.split(".")[0]
    return module_id in granted or perm in granted or any(p.startswith(perm + ".") for p in granted)


def has_permission(user, perm):
    """El rol admin siempre pasa; el resto se valida contra sus permisos y los de su puesto."""
    if user["role"] == "admin":
        return True
    return is_granted(effective_permissions(user), perm)


def require_permission(perm):
    """Bloquea el acceso si el usuario no tiene el modulo (o seccion) habilitado."""

    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            user = getattr(g, "current_user", None)
            if user is None:
                return jsonify({"error": "No autenticado"}), 401

            if not has_permission(user, perm):
                audit.record_denied(f"falta el permiso {perm} en {request.path}")
                return jsonify({"error": "Permiso denegado"}), 403

            return f(*args, **kwargs)

        return wrapper

    return decorator

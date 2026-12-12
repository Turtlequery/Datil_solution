"""Consultas SQL de la seguridad de acceso (usuarios, retos 2FA, bitacora).

Todo lo que debe ser atomico se resuelve en una sola sentencia (UPDATE ... WHERE ... RETURNING) para que dos
peticiones simultaneas no puedan usar el mismo reto, el mismo codigo o el mismo paso TOTP dos veces.
"""
from psycopg.types.json import Jsonb

from config import Config
from db import connection as c

from . import politica

USUARIO_SQL = (
    "SELECT id, usuario, nombre, rol, estado, correo, contrasena_hash, dos_pasos_metodo, dos_pasos_activo, "
    "dos_pasos_secreto_cifrado, dos_pasos_ultimo_paso, espejo_de FROM usuarios")


# ---------------------------------------------------------------- usuarios
def usuario_por_nombre(nombre: str):
    return c.fetch_one(USUARIO_SQL + " WHERE usuario = %s", (nombre,))


def usuario_por_id(usuario_id: int):
    return c.fetch_one(USUARIO_SQL + " WHERE id = %s", (usuario_id,))


def guardar_totp_pendiente(usuario_id: int, secreto_cifrado: str) -> bool:
    """Guarda el secreto aun sin activar (se activa al confirmar un codigo). No pisa una verificacion ya activa."""
    return c.execute(
        "UPDATE usuarios SET dos_pasos_metodo = 'totp', dos_pasos_secreto_cifrado = %s, dos_pasos_ultimo_paso = NULL "
        "WHERE id = %s AND NOT dos_pasos_activo", (secreto_cifrado, usuario_id)) == 1


def activar_totp(usuario_id: int) -> bool:
    return c.execute(
        "UPDATE usuarios SET dos_pasos_activo = TRUE "
        "WHERE id = %s AND NOT dos_pasos_activo AND dos_pasos_metodo = 'totp' AND dos_pasos_secreto_cifrado IS NOT NULL",
        (usuario_id,)) == 1


def activar_correo(usuario_id: int, correo: str) -> bool:
    """Activa el segundo paso por correo y deja `correo` (ya verificado) como correo de la cuenta.

    Lanza psycopg.errors.UniqueViolation si ese correo ya es de otra cuenta.
    """
    return c.execute(
        "UPDATE usuarios SET correo = %s, dos_pasos_metodo = 'correo', dos_pasos_secreto_cifrado = NULL, "
        "dos_pasos_ultimo_paso = NULL, dos_pasos_activo = TRUE WHERE id = %s AND NOT dos_pasos_activo",
        (correo, usuario_id)) == 1


def desactivar(usuario_id: int) -> None:
    c.execute("UPDATE usuarios SET dos_pasos_activo = FALSE, dos_pasos_metodo = NULL, dos_pasos_secreto_cifrado = NULL, "
              "dos_pasos_ultimo_paso = NULL WHERE id = %s", (usuario_id,))


def guardar_correo(usuario_id: int, correo: str) -> bool:
    """Deja `correo` (ya comprobado con un codigo) como correo de la cuenta. UniqueViolation si es de otra cuenta."""
    return c.execute("UPDATE usuarios SET correo = %s WHERE id = %s AND estado = 'activo'", (correo, usuario_id)) == 1


def marcar_paso(usuario_id: int, paso: int) -> bool:
    """Anota el paso TOTP usado. False si ese paso (o uno posterior) ya se uso: es una repeticion."""
    return c.execute(
        "UPDATE usuarios SET dos_pasos_ultimo_paso = %s WHERE id = %s "
        "AND (dos_pasos_ultimo_paso IS NULL OR dos_pasos_ultimo_paso < %s)", (paso, usuario_id, paso)) == 1


def cambiar_contrasena(usuario_id: int, contrasena_hash: str) -> None:
    c.execute("UPDATE usuarios SET contrasena_hash = %s, contrasena_cambiada_en = now() WHERE id = %s", (contrasena_hash, usuario_id))


# ---------------------------------------------------------------- sesiones
# "Abierta y vigente": sin cerrar, con actividad dentro del limite de inactividad y dentro de la vida maxima del token.
_VIGENTE_SQL = ("cerrada_en IS NULL AND ultima_actividad > now() - make_interval(secs => %(idle)s) "
                "AND iniciada_en > now() - make_interval(secs => %(age)s)")


def _vigencia() -> dict:
    return {"idle": Config.SESSION_TIMEOUT.total_seconds(), "age": Config.TOKEN_MAX_AGE.total_seconds()}


def sesiones_vigentes(usuario_id: int):
    return c.fetch_all(
        "SELECT id, jti, ip, dispositivo, iniciada_en, ultima_actividad FROM sesiones "
        "WHERE usuario_id = %(u)s AND " + _VIGENTE_SQL + " ORDER BY ultima_actividad DESC", {"u": usuario_id, **_vigencia()})


def contar_sesiones_vigentes() -> dict:
    """{usuario_id: n} de todas las cuentas con sesiones vigentes."""
    filas = c.fetch_all("SELECT usuario_id, count(*)::int AS n FROM sesiones WHERE " + _VIGENTE_SQL + " GROUP BY usuario_id", _vigencia())
    return {f["usuario_id"]: f["n"] for f in filas}


def cerrar_sesion(usuario_id: int, sesion_id: int):
    """Cierra una sesion del usuario (el id no es el jti: no sirve para nada fuera de esta tabla). Devuelve su jti o None."""
    fila = c.fetch_one("UPDATE sesiones SET cerrada_en = now() WHERE id = %s AND usuario_id = %s AND cerrada_en IS NULL RETURNING jti",
                       (sesion_id, usuario_id))
    return str(fila["jti"]) if fila else None


def cerrar_sesiones(usuario_id: int, excepto_jti: str | None = None) -> int:
    return c.execute("UPDATE sesiones SET cerrada_en = now() WHERE usuario_id = %s AND cerrada_en IS NULL "
                     "AND (%s::uuid IS NULL OR jti <> %s::uuid)", (usuario_id, excepto_jti, excepto_jti))


def cuentas():
    return c.fetch_all("SELECT id, usuario, nombre, rol, estado, correo, dos_pasos_activo, dos_pasos_metodo "
                       "FROM usuarios WHERE estado <> 'baja' ORDER BY id")


# ---------------------------------------------------------------- retos 2FA
def crear_desafio(desafio_id: str, usuario_id: int, proposito: str, metodo: str, ip: str, codigo_hash: str | None = None,
                  correo_destino: str | None = None):
    """El id lo genera quien llama porque el HMAC del codigo por correo depende de el."""
    return c.fetch_one(
        "INSERT INTO desafios_2fa (id, usuario_id, proposito, metodo, codigo_hash, correo_destino, ip, expira_en, envios, ultimo_envio_en) "
        "VALUES (%(id)s, %(u)s, %(p)s, %(m)s, %(h)s::varchar, %(d)s, %(ip)s, now() + make_interval(mins => %(v)s), "
        "        CASE WHEN %(h)s::varchar IS NULL THEN 0 ELSE 1 END, CASE WHEN %(h)s::varchar IS NULL THEN NULL ELSE now() END) "
        "RETURNING id, expira_en",
        {"id": desafio_id, "u": usuario_id, "p": proposito, "m": metodo, "h": codigo_hash, "d": correo_destino,
         "ip": (ip or "0.0.0.0")[:45], "v": politica.DESAFIO_VIGENCIA_MIN})


def desafio_vigente(desafio_id: str, proposito: str | None = None):
    """El reto si sigue sin usar, sin vencer y con intentos; si no, None."""
    return c.fetch_one(
        "SELECT * FROM desafios_2fa WHERE id = %s AND consumido_en IS NULL AND expira_en > now() AND intentos < %s "
        "AND (%s::text IS NULL OR proposito = %s)", (desafio_id, politica.DESAFIO_MAX_INTENTOS, proposito, proposito))


def reservar_intento(desafio_id: str):
    """Gasta un intento del reto ANTES de revisar el codigo (asi las peticiones en paralelo tampoco rebasan el tope)."""
    return c.fetch_one(
        "UPDATE desafios_2fa SET intentos = intentos + 1 WHERE id = %s AND consumido_en IS NULL "
        "AND expira_en > now() AND intentos < %s RETURNING *", (desafio_id, politica.DESAFIO_MAX_INTENTOS))


def consumir_desafio(desafio_id: str) -> bool:
    """Marca el reto como usado; solo una peticion puede lograrlo."""
    return c.execute("UPDATE desafios_2fa SET consumido_en = now() WHERE id = %s AND consumido_en IS NULL "
                     "AND expira_en > now()", (desafio_id,)) == 1


def renovar_codigo(desafio_id: str, codigo_hash: str) -> bool:
    """Cambia el codigo del reto por uno nuevo si aun hay envios y paso la espera minima."""
    return c.execute(
        "UPDATE desafios_2fa SET codigo_hash = %(h)s, envios = envios + 1, ultimo_envio_en = now(), "
        "       expira_en = now() + make_interval(mins => %(v)s) "
        "WHERE id = %(id)s AND consumido_en IS NULL AND expira_en > now() AND intentos < %(i)s AND envios < %(e)s "
        "AND (ultimo_envio_en IS NULL OR ultimo_envio_en < now() - make_interval(secs => %(w)s))",
        {"h": codigo_hash, "v": politica.DESAFIO_VIGENCIA_MIN, "id": desafio_id, "i": politica.DESAFIO_MAX_INTENTOS,
         "e": politica.CORREO_MAX_ENVIOS, "w": politica.CORREO_ESPERA_REENVIO_S}) == 1


def correos_recientes(usuario_id: int) -> int:
    """Correos de verificacion pedidos por el usuario en los ultimos 15 minutos (todos sus retos)."""
    return c.fetch_one(
        "SELECT COALESCE(sum(envios), 0)::int AS n FROM desafios_2fa WHERE usuario_id = %s AND metodo = 'correo' "
        "AND creado_en > now() - interval '15 minutes'", (usuario_id,))["n"]


# ---------------------------------------------------------------- bitacora
def auditar(usuario_id: int | None, accion: str, ip: str | None, objeto_id: str | None = None, cliente_id: int | None = None,
            resultado: str = "exito", motivo: str | None = None, despues: dict | None = None) -> None:
    """Deja rastro en auditoria_general (tabla de solo insercion). Nunca recibe secretos ni codigos."""
    c.execute(
        "INSERT INTO auditoria_general (usuario_id, cliente_id, accion, objeto_tipo, objeto_id, despues, ip, resultado, motivo) "
        "VALUES (%s, %s, %s, 'seguridad', %s, %s, %s, %s, %s)",
        (usuario_id, cliente_id, accion, objeto_id, Jsonb(despues) if despues is not None else None, ip, resultado, motivo))

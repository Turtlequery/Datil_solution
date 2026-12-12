"""Verificacion en dos pasos: activar (TOTP o correo), comprobar el segundo factor y desactivar.

Principios:
  * El secreto TOTP se guarda cifrado (AES-GCM, utils/cifrado.py) con el id del usuario como contexto.
  * Los codigos por correo NO se guardan: solo su HMAC-SHA256 con clave del servidor.
  * Un reto (desafios_2fa) acepta como maximo 5 codigos, vence a los 10 min y solo se usa una vez.
  * Un codigo TOTP no se acepta dos veces (se guarda el ultimo paso usado) ni uno anterior a ese.
  * Cada codigo equivocado cuenta para el bloqueo de la cuenta (bloqueo.py), igual que una contrasena equivocada.
  * Acciones sensibles (activar, desactivar) piden la contrasena otra vez, para que una sesion
    robada no baste para quitar la proteccion.
"""
import hashlib
import hmac
import secrets
import uuid

import psycopg
from werkzeug.security import check_password_hash

from config import Config
from utils import cifrado

from . import bloqueo, correo, politica, repositorio as repo, totp


class ErrorSeguridad(Exception):
    """Error que la API devuelve tal cual: mensaje en espanol, codigo HTTP y datos extra opcionales."""

    def __init__(self, mensaje: str, http: int = 400, **extra):
        super().__init__(mensaje)
        self.mensaje, self.http, self.extra = mensaje, http, extra


# ---------------------------------------------------------------- codigos y hashes
def _hmac(*partes) -> str:
    return hmac.new(Config.SECRET_KEY.encode(), "|".join(str(p) for p in partes).encode(), hashlib.sha256).hexdigest()


def _hash_correo(desafio_id, codigo: str) -> str:
    return _hmac("correo", desafio_id, codigo)


def _codigo_correo() -> str:
    return f"{secrets.randbelow(10 ** 6):06d}"


# ---------------------------------------------------------------- bloqueo y errores comunes
def reto_expirado() -> ErrorSeguridad:
    return ErrorSeguridad("La verificación expiró o ya no es válida. Inicia sesión de nuevo.", 401, restart=True)


def _no_bloqueado(usuario: str, ip: str) -> None:
    est = bloqueo.estado(usuario, ip)
    if est.bloqueado:
        raise ErrorSeguridad(bloqueo.mensaje_bloqueo(est.segundos), 429, retry_after=est.segundos)


def _fallo(usuario, ip: str, motivo: str = bloqueo.MOTIVO_CODIGO, mensaje: str = "Código incorrecto") -> ErrorSeguridad:
    """Registra el fallo (cuenta para el bloqueo) y arma el error: 429 si con este fallo la cuenta se bloquea."""
    bloqueo.registrar(usuario["usuario"], usuario["id"], False, ip, motivo)
    est = bloqueo.estado(usuario["usuario"], ip)
    if est.bloqueado:
        return ErrorSeguridad(bloqueo.mensaje_bloqueo(est.segundos), 429, retry_after=est.segundos)
    return ErrorSeguridad(mensaje, 401, attempts_left=est.intentos_restantes)


def reautenticar(usuario, contrasena: str, ip: str) -> None:
    """Pide la contrasena otra vez antes de una accion sensible. Un fallo cuenta para el bloqueo."""
    _no_bloqueado(usuario["usuario"], ip)
    if not check_password_hash(usuario["contrasena_hash"], contrasena or ""):
        err = _fallo(usuario, ip, bloqueo.MOTIVO_CREDENCIALES, "Contraseña incorrecta")
        if err.http == 401:  # el 401 haria que el navegador cierre la sesion; aqui la sesion sigue siendo valida
            err.http = 403
        raise err


# ---------------------------------------------------------------- comprobar un codigo
def _secreto(usuario) -> str:
    try:
        return cifrado.descifrar(usuario["dos_pasos_secreto_cifrado"], f"usuarios.dos_pasos_secreto.{usuario['id']}")
    except (cifrado.CifradoError, TypeError):
        raise ErrorSeguridad("No se pudo leer el segundo factor de esta cuenta. Contacta al administrador.", 500)


def _desafio(usuario, desafio_id, proposito: str):
    """El reto vigente del usuario para ese proposito; ErrorSeguridad si no existe, no es suyo o ya no sirve."""
    try:
        desafio_id = str(uuid.UUID(str(desafio_id)))
    except (ValueError, AttributeError):
        raise reto_expirado()
    desafio = repo.desafio_vigente(desafio_id, proposito)
    if desafio is None or desafio["usuario_id"] != usuario["id"]:
        raise reto_expirado()
    return desafio


CODIGO_DEMO = "000000"


def _comprobar_factor(usuario, texto: str, desafio) -> bool:
    """TOTP o codigo del correo del usuario con la verificacion ya activa (o 000000 si es una cuenta demo)."""
    if usuario.get("espejo_de"):
        return hmac.compare_digest(texto, CODIGO_DEMO)
    if usuario["dos_pasos_metodo"] == "totp":
        paso = totp.verificar(_secreto(usuario), texto, usuario["dos_pasos_ultimo_paso"])
        return paso is not None and repo.marcar_paso(usuario["id"], paso)
    if usuario["dos_pasos_metodo"] == "correo":
        return _coincide_correo(desafio, texto)
    return False


def _coincide_correo(desafio, texto: str) -> bool:
    if desafio is None or not desafio["codigo_hash"] or len(texto) != politica.TOTP_DIGITOS or not texto.isdigit():
        return False
    return hmac.compare_digest(desafio["codigo_hash"], _hash_correo(desafio["id"], texto))


def _verificar(usuario, texto, ip: str, desafio_id=None, proposito=None, comprobar=_comprobar_factor) -> None:
    """Revisa un codigo respetando bloqueo, tope de intentos del reto y un solo uso. Lanza ErrorSeguridad si falla."""
    _no_bloqueado(usuario["usuario"], ip)
    texto = (texto or "").strip()
    if not texto:
        raise ErrorSeguridad("Escribe el código", 400)
    desafio = None
    if desafio_id is not None:
        desafio = repo.reservar_intento(_desafio(usuario, desafio_id, proposito)["id"])  # gasta el intento antes de mirar el codigo
        if desafio is None:
            raise reto_expirado()
    if not comprobar(usuario, texto, desafio):
        raise _fallo(usuario, ip)
    if desafio is not None and not repo.consumir_desafio(desafio["id"]):
        raise _fallo(usuario, ip)


def verificar_segundo_factor(usuario, texto, ip: str, desafio_id=None, proposito: str = "accion") -> None:
    """Comprueba el segundo factor de un usuario con la verificacion activa (login y acciones sensibles).

    Con el correo como factor hace falta el reto (`desafio_id`) donde se envio el codigo.
    """
    if usuario["dos_pasos_metodo"] == "correo" and desafio_id is None:
        raise ErrorSeguridad("Pide primero el código a tu correo", 400)
    _verificar(usuario, texto, ip, desafio_id, proposito)


# ---------------------------------------------------------------- retos por correo
def _enviar_codigo_correo(usuario, destino: str, proposito: str, ip: str, motivo: str, correo_destino: str | None = None) -> dict:
    if repo.correos_recientes(usuario["id"]) >= politica.CORREO_MAX_ENVIOS_15MIN:
        raise ErrorSeguridad("Pediste demasiados códigos. Espera unos minutos e inténtalo de nuevo.", 429, retry_after=300)
    desafio_id, codigo = str(uuid.uuid4()), _codigo_correo()
    repo.crear_desafio(desafio_id, usuario["id"], proposito, "correo", ip, _hash_correo(desafio_id, codigo), correo_destino)
    try:
        correo.enviar_codigo(destino, codigo, motivo)
    except correo.CorreoNoDisponible:
        raise ErrorSeguridad("No se pudo enviar el código por correo. Intenta más tarde.", 503)
    return {"challenge": desafio_id, "method": "correo", "email": correo.enmascarar(destino),
            "resend_in": politica.CORREO_ESPERA_REENVIO_S, "valid_minutes": politica.DESAFIO_VIGENCIA_MIN}


def reto_de_inicio_de_sesion(usuario, ip: str) -> dict:
    """Reto que se entrega al navegador tras acertar la contrasena de una cuenta con verificacion activa."""
    if usuario["dos_pasos_metodo"] == "correo":
        return _enviar_codigo_correo(usuario, usuario["correo"], "login", ip, "iniciar sesión en Datil")
    desafio_id = str(uuid.uuid4())
    repo.crear_desafio(desafio_id, usuario["id"], "login", "totp", ip)
    return {"challenge": desafio_id, "method": "totp", "recovery_email": correo.enmascarar(usuario["correo"])}


def _secreto_pendiente(usuario) -> str | None:
    """El secreto que la cuenta ya recibio y aun no activa. Se reutiliza: si cada inicio de sesion generara uno nuevo,
    el QR que la persona ya escaneo dejaria de servir y su app lo reemplazaria por el siguiente."""
    if usuario["dos_pasos_activo"] or usuario["dos_pasos_metodo"] != "totp" or not usuario["dos_pasos_secreto_cifrado"]:
        return None
    try:
        return cifrado.descifrar(usuario["dos_pasos_secreto_cifrado"], f"usuarios.dos_pasos_secreto.{usuario['id']}")
    except (cifrado.CifradoError, TypeError):
        return None  # cifrado con otra clave: se genera uno nuevo


def reto_demo(usuario, ip: str) -> dict:
    """Cuenta demo de solo lectura: el segundo paso es siempre 000000 y la pantalla lo dice."""
    desafio_id = str(uuid.uuid4())
    repo.crear_desafio(desafio_id, usuario["id"], "login", "totp", ip)
    return {"challenge": desafio_id, "method": "demo", "demo_code": CODIGO_DEMO}


def reto_de_registro(usuario, ip: str) -> dict:
    """Primer inicio de sesion de una cuenta sin segundo paso: genera su secreto TOTP (aun inactivo) y el reto.

    Se activa cuando el usuario escribe un codigo valido de su app (acceso.segundo_paso). El secreto solo viaja
    mientras la cuenta no lo ha activado; despues nunca se vuelve a mostrar.
    """
    if not cifrado.disponible():
        raise ErrorSeguridad("El servidor no tiene la clave de cifrado (CIFRADO_DATIL) para guardar el secreto de forma segura.", 503)
    secreto = _secreto_pendiente(usuario)
    if secreto is None:
        secreto = totp.nuevo_secreto()
        if not repo.guardar_totp_pendiente(usuario["id"], cifrado.cifrar(secreto, f"usuarios.dos_pasos_secreto.{usuario['id']}")):
            raise ErrorSeguridad("No se pudo preparar la verificación. Intenta de nuevo.", 409)
    desafio_id = str(uuid.uuid4())
    repo.crear_desafio(desafio_id, usuario["id"], "login", "totp", ip)
    return {"challenge": desafio_id, "method": "totp",
            "setup": {"secret": secreto, "uri": totp.uri_aprovisionamiento(secreto, usuario["usuario"]), "issuer": politica.EMISOR_TOTP}}


def reenviar_codigo(usuario, desafio_id, ip: str, proposito: str = "login") -> dict:
    """Manda otro codigo por correo para el mismo reto (maximo 3 envios, con espera entre uno y otro)."""
    _no_bloqueado(usuario["usuario"], ip)
    desafio = _desafio(usuario, desafio_id, proposito)
    if desafio["metodo"] != "correo":
        raise ErrorSeguridad("Este inicio de sesión no usa código por correo", 400)
    destino = desafio["correo_destino"] or usuario["correo"]
    if repo.correos_recientes(usuario["id"]) >= politica.CORREO_MAX_ENVIOS_15MIN:
        raise ErrorSeguridad("Pediste demasiados códigos. Espera unos minutos e inténtalo de nuevo.", 429, retry_after=300)
    codigo = _codigo_correo()
    if not repo.renovar_codigo(desafio["id"], _hash_correo(desafio["id"], codigo)):
        raise ErrorSeguridad(
            f"Espera {politica.CORREO_ESPERA_REENVIO_S} segundos entre envíos. Máximo {politica.CORREO_MAX_ENVIOS} por inicio de sesión.", 429,
            retry_after=politica.CORREO_ESPERA_REENVIO_S)
    try:
        correo.enviar_codigo(destino, codigo, _MOTIVOS[proposito])
    except correo.CorreoNoDisponible:
        raise ErrorSeguridad("No se pudo enviar el código por correo.", 503)
    return {"challenge": str(desafio["id"]), "method": "correo", "email": correo.enmascarar(destino),
            "resend_in": politica.CORREO_ESPERA_REENVIO_S}


_MOTIVOS = {
    "login": "iniciar sesión en Datil",
    "recuperacion": "recuperar el acceso a tu cuenta de Datil",
    "vincular": "vincular este correo a tu cuenta de Datil",
}


# ---------------------------------------------------------------- recuperacion: se perdio la app autenticadora
def solicitar_recuperacion(usuario, ip: str) -> dict:
    """Manda al correo registrado un codigo de un solo uso (solo el codigo: nunca el QR ni un enlace).

    Quien llama ya valido la contrasena (tiene un reto de inicio de sesion). Sin correo registrado no hay forma de
    comprobar que es la persona: se le dice que pida el reinicio a un administrador.
    """
    _no_bloqueado(usuario["usuario"], ip)
    destino = usuario["correo"]
    if not destino:
        raise ErrorSeguridad("Tu cuenta no tiene un correo de recuperación registrado. Pide a un administrador que reinicie tu verificación.", 409)
    reto = _enviar_codigo_correo(usuario, destino, "recuperacion", ip, _MOTIVOS["recuperacion"], destino)
    repo.auditar(usuario["id"], "2fa_recuperar_solicitar", ip, str(usuario["id"]))
    return reto


def confirmar_recuperacion(usuario, desafio_id, codigo: str, ip: str) -> None:
    """Comprueba el codigo del correo (cuenta para el bloqueo si falla; un solo uso, 5 intentos, 10 min)."""
    _verificar(usuario, codigo, ip, desafio_id, "recuperacion", comprobar=lambda _u, texto, d: _coincide_correo(d, texto))


# ---------------------------------------------------------------- correo de recuperacion de la cuenta
def iniciar_vinculo_correo(usuario, contrasena: str, destino: str | None, ip: str) -> dict:
    """Primero se comprueba que el usuario controla el correo: se le manda un codigo antes de guardarlo."""
    reautenticar(usuario, contrasena, ip)
    if usuario["dos_pasos_activo"] and usuario["dos_pasos_metodo"] == "correo":
        raise ErrorSeguridad("Tu correo ya es tu segundo paso. Para cambiarlo desactiva la verificación y vuelve a activarla.", 409)
    destino = (destino or "").strip().lower()
    if not correo.es_valido(destino):
        raise ErrorSeguridad("El correo no es válido", 400)
    if destino == (usuario["correo"] or ""):
        raise ErrorSeguridad("Ese ya es el correo de tu cuenta", 400)
    return _enviar_codigo_correo(usuario, destino, "vincular", ip, _MOTIVOS["vincular"], destino)


def confirmar_vinculo_correo(usuario, desafio_id, codigo: str, ip: str) -> None:
    destino = _desafio(usuario, desafio_id, "vincular")["correo_destino"]
    _verificar(usuario, codigo, ip, desafio_id, "vincular", comprobar=lambda _u, texto, d: _coincide_correo(d, texto))
    try:
        guardado = repo.guardar_correo(usuario["id"], destino)
    except psycopg.errors.UniqueViolation:
        raise ErrorSeguridad("Ese correo ya está registrado en otra cuenta.", 409)
    if not guardado:
        raise ErrorSeguridad("No se pudo guardar el correo. Vuelve a empezar.", 409)
    repo.auditar(usuario["id"], "correo_vincular", ip, str(usuario["id"]))


def solicitar_codigo_accion(usuario, contrasena: str, ip: str) -> dict:
    """Para quien usa el correo como segundo paso: manda el codigo que pedira desactivar o regenerar los respaldos."""
    reautenticar(usuario, contrasena, ip)
    if not (usuario["dos_pasos_activo"] and usuario["dos_pasos_metodo"] == "correo"):
        raise ErrorSeguridad("Tu cuenta no usa código por correo", 400)
    return _enviar_codigo_correo(usuario, usuario["correo"], "accion", ip, "confirmar un cambio de seguridad en Datil")


# ---------------------------------------------------------------- estado y activacion
def estado(usuario) -> dict:
    activo = bool(usuario["dos_pasos_activo"])
    return {
        "active": activo,
        "method": usuario["dos_pasos_metodo"] if activo else None,
        "email": correo.enmascarar(usuario["correo"]),
        "totp_pending": (not activo) and usuario["dos_pasos_metodo"] == "totp" and bool(usuario["dos_pasos_secreto_cifrado"]),
        "available_methods": {"totp": cifrado.disponible(), "correo": correo.disponible()},
    }


def _exigir_sin_activar(usuario) -> None:
    if usuario["dos_pasos_activo"]:
        raise ErrorSeguridad("La verificación en dos pasos ya está activa. Desactívala primero para cambiar de método.", 409)


def iniciar_totp(usuario, contrasena: str, ip: str) -> dict:
    """Genera un secreto nuevo (aun inactivo) y devuelve lo que la app autenticadora necesita."""
    reautenticar(usuario, contrasena, ip)
    _exigir_sin_activar(usuario)
    if not cifrado.disponible():
        raise ErrorSeguridad("El servidor no tiene la clave de cifrado (CIFRADO_DATIL) para guardar el secreto de forma segura.", 503)
    secreto = totp.nuevo_secreto()
    repo.guardar_totp_pendiente(usuario["id"], cifrado.cifrar(secreto, f"usuarios.dos_pasos_secreto.{usuario['id']}"))
    return {"secret": secreto, "uri": totp.uri_aprovisionamiento(secreto, usuario["usuario"]), "issuer": politica.EMISOR_TOTP}


def confirmar_totp(usuario, codigo: str, ip: str) -> None:
    """Activa la verificacion al probar que la app genera codigos validos."""
    _exigir_sin_activar(usuario)
    if usuario["dos_pasos_metodo"] != "totp" or not usuario["dos_pasos_secreto_cifrado"]:
        raise ErrorSeguridad("Primero genera el código QR", 400)

    def comprobar(u, texto, _desafio):
        paso = totp.verificar(_secreto(u), texto)
        return paso is not None and repo.marcar_paso(u["id"], paso)

    _verificar(usuario, codigo, ip, comprobar=comprobar)
    if not repo.activar_totp(usuario["id"]):
        raise ErrorSeguridad("No se pudo activar. Vuelve a empezar.", 409)
    repo.auditar(usuario["id"], "2fa_activar", ip, str(usuario["id"]), despues={"metodo": "totp"})


def iniciar_correo(usuario, contrasena: str, destino: str | None, ip: str) -> dict:
    """Manda un codigo al correo (el de la cuenta o uno nuevo) para comprobar que el usuario lo controla."""
    reautenticar(usuario, contrasena, ip)
    _exigir_sin_activar(usuario)
    destino = (destino or usuario["correo"] or "").strip().lower()
    if not destino:
        raise ErrorSeguridad("Escribe el correo donde recibirás los códigos", 400)
    if not correo.es_valido(destino):
        raise ErrorSeguridad("El correo no es válido", 400)
    return _enviar_codigo_correo(usuario, destino, "activacion", ip, "activar la verificación en dos pasos en Datil", destino)


def confirmar_correo(usuario, desafio_id, codigo: str, ip: str) -> None:
    _exigir_sin_activar(usuario)
    destino = _desafio(usuario, desafio_id, "activacion")["correo_destino"]
    _verificar(usuario, codigo, ip, desafio_id, "activacion", comprobar=lambda _u, texto, d: _coincide_correo(d, texto))
    try:
        activado = repo.activar_correo(usuario["id"], destino)
    except psycopg.errors.UniqueViolation:
        raise ErrorSeguridad("Ese correo ya está registrado en otra cuenta.", 409)
    if not activado:
        raise ErrorSeguridad("No se pudo activar. Vuelve a empezar.", 409)
    repo.auditar(usuario["id"], "2fa_activar", ip, str(usuario["id"]), despues={"metodo": "correo"})


# ---------------------------------------------------------------- cambios con la verificacion activa
def _exigir_activa(usuario) -> None:
    if not usuario["dos_pasos_activo"]:
        raise ErrorSeguridad("La verificación en dos pasos no está activa", 409)


def desactivar(usuario, contrasena: str, codigo: str, desafio_id, ip: str) -> None:
    reautenticar(usuario, contrasena, ip)
    _exigir_activa(usuario)
    verificar_segundo_factor(usuario, codigo, ip, desafio_id)
    repo.desactivar(usuario["id"])
    repo.auditar(usuario["id"], "2fa_desactivar", ip, str(usuario["id"]), despues={"metodo": usuario["dos_pasos_metodo"]})

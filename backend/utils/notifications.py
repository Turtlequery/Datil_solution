"""Avisos del consultor a sus clientes y del sistema (tabla avisos)."""
from db import connection as c
from db import integraciones as integraciones_repo
from db.connection import iso

from flask import current_app

from utils import avisos_correo, cifrado, entrega, telegram

KINDS = ("aviso", "riesgo", "accion")  # aviso general, alerta de riesgo, accion sugerida
ALERT = "alerta"  # lo genera el sistema cuando se cumple una alerta del cliente; el consultor no lo manda

SQL = ("SELECT a.uid, a.fecha_hora, a.tipo, a.titulo, a.mensaje, a.leido, cl.usuario AS cliente, de.usuario AS de, de.nombre AS de_nombre, "
       "COALESCE((SELECT json_agg(json_build_object('canal', e.canal, 'estado', e.estado) ORDER BY e.id) FROM envios_aviso e WHERE e.aviso_id = a.id), '[]'::json) AS entregas "
       "FROM avisos a JOIN usuarios cl ON cl.id = a.cliente_id LEFT JOIN usuarios de ON de.id = a.de_usuario_id")


def _item(r):
    return {"id": str(r["uid"]), "date": iso(r["fecha_hora"]), "from": r["de"] or "sistema",
            "from_name": r["de_nombre"] or "Datil Solution", "kind": r["tipo"], "title": r["titulo"],
            "message": r["mensaje"], "read": r["leido"], "delivery": r["entregas"]}


def load(recipient=None):
    """{usuario: [aviso, ...]} del mas viejo al mas nuevo; con `recipient`, solo ese usuario (la llave siempre existe)."""
    rows = c.fetch_all(SQL + (" WHERE cl.usuario = %s" if recipient else "") + " ORDER BY a.fecha_hora, a.id",
                       (recipient,) if recipient else ())
    data = {recipient: []} if recipient else {}
    for r in rows:
        data.setdefault(r["cliente"], []).append(_item(r))
    return data


def telegram_context(user_id):
    """Contexto con que se cifra el chat de Telegram: lo ata a la fila del usuario."""
    return f"usuarios.telegram_chat:{user_id}"


def telegram_chat(username):
    """Chat de Telegram del usuario (descifrado), o None si no lo enlazo o no se puede descifrar."""
    row = c.fetch_one("SELECT id, telegram_chat_cifrado FROM usuarios WHERE usuario = %s", (username,))
    if not row or not row["telegram_chat_cifrado"]:
        return None
    try:
        return cifrado.descifrar(row["telegram_chat_cifrado"], telegram_context(row["id"]))
    except cifrado.CifradoError:
        return None  # sin clave, con otra clave o alterado: no se manda nada


def correo_de(username):
    """Correo registrado del usuario activo, o None. Es el mismo que usa para el segundo paso de acceso."""
    row = c.fetch_one("SELECT correo FROM usuarios WHERE usuario = %s AND estado = 'activo'", (username,))
    return row["correo"] if row and row["correo"] else None


def canales_de(username):
    """(canales, chat de Telegram, correo) por los que hoy se le puede avisar a `username`."""
    chat, destino = telegram_chat(username), correo_de(username)
    canales = entrega.canales(preferencias(username), tiene_telegram=chat is not None and telegram.enabled(),
                              tiene_correo=destino is not None and avisos_correo.enabled())
    return canales, chat, destino


def a_administradores(titulo, texto):
    """Telegram y correo a cada administrador activo que los tenga y no los haya apagado (el admin no tiene bandeja web).

    Devuelve a cuantos se les aviso por algun canal externo."""
    return sum(a_usuario(admin, titulo, texto) for admin in integraciones_repo.administradores())


def a_usuario(username, titulo, texto):
    """Telegram y correo a `username` si los tiene y no los apago (sin bandeja web). True si salio por algun canal."""
    canales, chat, destino = canales_de(username)
    if "telegram" in canales:
        telegram.send(chat, f"Datil Solutions · {titulo}\n\n{texto}")
    if "correo" in canales:
        avisos_correo.send(destino, titulo, texto)
    return len(canales) > 1        # "web" siempre va en la lista: solo cuenta si hubo un canal externo


def add(recipient, sender, kind, title, message, event_id=None):
    """Guarda un aviso de `sender` (dict con username y name) para el usuario `recipient`. El sistema no tiene fila de usuario."""
    row = c.fetch_one(
        "INSERT INTO avisos (cliente_id, de_usuario_id, tipo, titulo, mensaje, evento_alerta_id) "
        "VALUES ((SELECT id FROM usuarios WHERE usuario = %s), (SELECT id FROM usuarios WHERE usuario = %s), %s, %s, %s, %s) "
        "RETURNING uid", (recipient, sender["username"], kind, title, message, event_id))
    _entregar(recipient, row["uid"], title, f"{title}\n\n{message}\n\n{sender['name']} · Datil Solutions")
    return _item(c.fetch_one(SQL + " WHERE a.uid = %s", (row["uid"],)))


def preferencias(recipient):
    """{canal: activa} de las preferencias guardadas del usuario (los canales sin fila no aparecen)."""
    return {r["canal"]: r["activa"] for r in c.fetch_all(
        "SELECT p.canal, p.activa FROM preferencias_alerta p JOIN usuarios u ON u.id = p.usuario_id WHERE u.usuario = %s", (recipient,))}


def guardar_preferencias(recipient, cambios):
    for canal, activa in cambios.items():
        c.execute("INSERT INTO preferencias_alerta (usuario_id, canal, activa) VALUES ((SELECT id FROM usuarios WHERE usuario = %s), %s, %s)"
                  " ON CONFLICT (usuario_id, canal) DO UPDATE SET activa = EXCLUDED.activa", (recipient, canal, activa))


def _asentar(aviso_uid, canal, ok, error=None):
    estado, detalle = entrega.resultado(ok, error)
    c.execute("INSERT INTO envios_aviso (aviso_id, canal, estado, enviado_en, error)"
              " VALUES ((SELECT id FROM avisos WHERE uid = %s), %s, %s, CASE WHEN %s = 'enviado' THEN now() END, %s)",
              (aviso_uid, canal, estado, estado, detalle))


def _constancia(aviso_uid, canal):
    """Funcion que el hilo de envio llama al terminar para asentar si el canal entrego el aviso."""
    app = current_app._get_current_object()

    def al_terminar(ok, error):
        with app.app_context():   # el envio termina en otro hilo, fuera de la peticion
            _asentar(aviso_uid, canal, ok, error)

    return al_terminar


def _entregar(recipient, aviso_uid, titulo, texto):
    """Manda el aviso por los canales que corresponden y deja constancia de cada envio (RF-11).

    La bandeja web ya lo tiene; Telegram y correo solo si el usuario los tiene y no los desactivo, y su resultado se asienta cuando se sabe."""
    usados, chat, destino = canales_de(recipient)
    _asentar(aviso_uid, "web", True)
    if "telegram" in usados:
        telegram.send(chat, texto, _constancia(aviso_uid, "telegram"))
    if "correo" in usados:
        avisos_correo.send(destino, titulo, texto, _constancia(aviso_uid, "correo"))


def mark_read(recipient, notification_id):
    """Marca como leido un aviso del usuario; None si no existe."""
    n = c.execute("UPDATE avisos SET leido = TRUE, leido_en = COALESCE(leido_en, now()) "
                  "WHERE uid::text = %s AND cliente_id = (SELECT id FROM usuarios WHERE usuario = %s)", (notification_id, recipient))
    if not n:
        return None
    return _item(c.fetch_one(SQL + " WHERE a.uid::text = %s", (notification_id,)))


def sent_dates(sender):
    """Fechas de los avisos que mando un usuario (constancia del consultor)."""
    return [iso(r["fecha_hora"]) for r in c.fetch_all(
        "SELECT a.fecha_hora FROM avisos a JOIN usuarios u ON u.id = a.de_usuario_id WHERE u.usuario = %s", (sender,))]

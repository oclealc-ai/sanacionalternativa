"""
Sanación Alternativa - sitio público conectado a la base de datos de CitaNet.

Sirve el index.html con los horarios disponibles de la agenda, filtrables por especialista y servicio.
El cliente inicia sesión (o se registra) con el mismo flujo de CitaNet y reserva
llamando a la ruta de reserva de CitaNet (/cliente/reservar_cita), por eso aquí
NO se registran los blueprints de routes/.

Requiere en la misma carpeta:
  - config.py            (con SQLALCHEMY_DATABASE_URI apuntando a la BD de CitaNet
                          y SECRET_KEY propio de este sitio)
  - modelos.py           (el de CitaNet, el vigente)
  - templates/index.html y templates/_horarios.html
  - static/img/...       (imagen01.jpeg a imagen04.jpeg)
"""
import logging
import re
import time
from datetime import datetime, timedelta
from html import unescape
from zoneinfo import ZoneInfo

import requests
from flask import Flask, render_template, request, session, redirect, url_for, jsonify
from sqlalchemy import and_, or_

import config
from modelos import (db, Empresa, Cita, EstatusCita, Cliente, ClienteEmpresa, CitaCliente, Pais, Publicidad,
                     movCuenta, Resena, Usuario, Producto, ProductoUsuario, ConfiguracionWhatsapp,
                     ConfiguracionPagina)

# ----------------------------------------
# AJUSTES DEL SITIO
# ----------------------------------------
SLUG_EMPRESA     = "ac3785dd"             # Empresa "Sanación Alternativa" en CitaNet
# Los horarios se filtran por especialista desde la página (usuarios tipo 'staff' de la empresa).
DIAS_ADELANTE    = 15                     # Valor predeterminado si no hay configuración por empresa
ZONA_HORARIA     = "America/Mexico_City"  # Las citas se guardan en hora local

# CitaNet corre en el mismo servidor (gunicorn en 127.0.0.1:5001). Este sitio le pide
# el código por WhatsApp, el alta y la reserva, así no se duplica nada de esa lógica.
CITANET_INTERNAL_URL = getattr(config, "CITANET_INTERNAL_URL", "http://127.0.0.1:5001")

# Publicidad (carrusel vertical): la misma que CitaNet muestra en su página.
# Las imágenes viven en CitaNet; si config.py define PUBLICIDAD_IMG_BASE se usa esa URL base
# (debe terminar en "/"), por ejemplo "https://www.citanet.com.mx/static/".
PUBLICIDAD_IMG_BASE = getattr(config, "PUBLICIDAD_IMG_BASE", "https://www.citanet.com.mx/static/")
PUBLICIDAD_MAX      = 20                  # Máximo de anuncios en el carrusel
ID_EMPRESA_CITANET  = 1                   # Empresa maestra: sus anuncios no requieren pago

# Reseñas: empresa a la que se guardan y se leen las reseñas de este sitio.
ID_EMPRESA_RESENAS = 2                    # Empresa de CitaNet dueña de las reseñas
ID_USUARIO_RESENA  = None                 # Especialista al que van dirigidas (None = a la empresa en general)
RESENAS_MAX        = 30                   # Máximo de reseñas en el carrusel
RESENA_MIN_CARS    = 3                    # Mínimo y máximo de caracteres del comentario
RESENA_MAX_CARS    = 500
RESENA_ESPERA_SEG  = 60                   # Segundos mínimos entre una reseña y otra del mismo visitante

NOMBRES_DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
NOMBRES_MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)

# Configuración de Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__, template_folder="templates")

# Sesión del cliente: cookie firmada que dura 1 año y se renueva en cada visita; solo
# termina al pulsar "Cerrar sesión". config.SECRET_KEY debe ser fijo y distinto al de CitaNet.
app.config.update(
    SECRET_KEY=config.SECRET_KEY,
    SESSION_COOKIE_NAME="sanacion_session",
    PERMANENT_SESSION_LIFETIME=timedelta(days=365),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=getattr(config, "COOKIE_SEGURA", True),  # False solo para probar en http local
)
app.config["SQLALCHEMY_DATABASE_URI"] = config.SQLALCHEMY_DATABASE_URI
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
# Evita "MySQL server has gone away" cuando el sitio pasa un rato sin visitas
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True, "pool_recycle": 280}

db.init_app(app)


# ----------------------------------------
# FUNCIONES AUXILIARES
# ----------------------------------------
def ahora_local():
    """Fecha y hora actual en la zona horaria del negocio (sin tzinfo)."""
    try:
        return datetime.now(ZoneInfo(ZONA_HORARIA)).replace(tzinfo=None)
    except Exception:
        # Si el servidor no tiene la base de zonas horarias, usamos la hora del sistema
        return datetime.now()


def agrupar_horarios(citas, ahora, etiquetas=None):
    """
    Agrupa [(idCita, fecha, hora, idUsuario), ...] por día con el formato que espera index.html.
    `etiquetas` es {idUsuario: nombre}; si se manda, cada horario lleva el nombre del especialista.
    """
    hoy = ahora.date()
    manana = hoy + timedelta(days=1)
    grupos = {}
    etiquetas = etiquetas or {}

    for id_cita, fecha, hora, id_usuario in citas:
        if fecha not in grupos:
            if fecha == hoy:
                titulo = "Hoy"
            elif fecha == manana:
                titulo = "Mañana"
            else:
                titulo = NOMBRES_DIAS[fecha.weekday()].capitalize()
            grupos[fecha] = {
                "fecha": fecha,
                "titulo": titulo,
                "fecha_larga": f"{NOMBRES_DIAS[fecha.weekday()]}, {fecha.day} de {NOMBRES_MESES[fecha.month - 1]}",
                "horarios": [],
            }
        grupos[fecha]["horarios"].append({
            "idCita": id_cita,
            "hora": hora.strftime("%H:%M"),
            "especialista": etiquetas.get(id_usuario),
        })

    return list(grupos.values())


def obtener_filtros(id_empresa):
    """
    Datos de los filtros de la página:
      - especialistas: [{"id", "nombre"}] solo usuarios tipo 'staff' de la empresa.
      - servicios: {idUsuario: [{"id", "nombre", "minutos"}]} según producto_usuario
        (solo productos tipo 'servicio' y activos de la empresa).
    """
    especialistas, servicios = [], {}
    try:
        staff = (
            db.session.query(Usuario.idUsuario, Usuario.nombreUsuario, Usuario.alias, Usuario.usuario)
            .filter(Usuario.idEmpresa == id_empresa, Usuario.tipoUsuario == "staff")
            .all()
        )
        especialistas = sorted(
            ({"id": u.idUsuario, "nombre": (u.nombreUsuario or u.alias or u.usuario or "").strip()} for u in staff),
            key=lambda e: e["nombre"].lower(),
        )
        if especialistas:
            filas = (
                db.session.query(ProductoUsuario.idUsuario, Producto.idProducto, Producto.nombre, Producto.tiempoEstimado)
                .join(Producto, Producto.idProducto == ProductoUsuario.idProducto)
                .filter(
                    ProductoUsuario.idUsuario.in_([e["id"] for e in especialistas]),
                    Producto.idEmpresa == id_empresa,
                    Producto.tipo == "servicio",
                    Producto.activo == True,  # noqa: E712
                )
                .order_by(Producto.nombre)
                .all()
            )
            for f in filas:
                servicios.setdefault(f.idUsuario, []).append(
                    {"id": f.idProducto, "nombre": f.nombre, "minutos": f.tiempoEstimado or 0}
                )
    except Exception:
        db.session.rollback()
        logger.exception("Error consultando especialistas y servicios para los filtros.")
        return [], {}
    return especialistas, servicios


def _filtrar_por_servicio(citas, servicio):
    """
    Deja solo los horarios en los que se puede tomar `servicio`:
      - Cita con servicio fijo (clase): debe ser ese mismo servicio.
      - Cita individual: si el servicio dura más que un espacio, hacen falta los espacios
        siguientes del mismo especialista, seguidos y también disponibles (como lo hace CitaNet
        con idCitaMaestra).
    """
    minutos = servicio["minutos"] or 0
    por_hora = {(c.idUsuario, c.fechaCita, c.horaCita): c for c in citas}
    resultado = []

    for c in citas:
        if c.idProducto is not None:
            if c.idProducto == servicio["id"]:
                resultado.append(c)
            continue

        duracion = c.duracion or 0
        if (c.cupoMaximo or 1) > 1 or duracion <= 0 or minutos <= duracion:
            resultado.append(c)
            continue

        cubierto, actual, ok = duracion, c, True
        while cubierto < minutos:
            siguiente_hora = (datetime.combine(actual.fechaCita, actual.horaCita)
                              + timedelta(minutes=actual.duracion)).time()
            sig = por_hora.get((c.idUsuario, c.fechaCita, siguiente_hora))
            if sig is None or sig.idProducto is not None or (sig.cupoMaximo or 1) > 1 or not sig.duracion:
                ok = False
                break
            cubierto += sig.duracion
            actual = sig
        if ok:
            resultado.append(c)

    return resultado


def obtener_horarios(id_usuario=None, id_producto=None, filtros=None):
    """
    Devuelve (horarios_por_dia, error_horarios).
    Un horario disponible es una cita en estatus 'Disponible' de un especialista (staff) de la empresa,
    con lugar libre, dentro de los próximos DIAS_ADELANTE días y que no haya pasado.
      - id_usuario: solo ese especialista (None = todos los especialistas).
      - id_producto: solo horarios donde ese especialista puede dar ese servicio (requiere id_usuario).
      - filtros: resultado de obtener_filtros() si ya se consultó (evita repetir consultas).
    """
    try:
        id_empresa = id_empresa_sitio()
        if id_empresa is None:
            logger.error("No se encontró la empresa con slug %s.", SLUG_EMPRESA)
            return [], True

        id_disponible = db.session.query(EstatusCita.idEstatus).filter(EstatusCita.nombre == "Disponible").scalar()
        if id_disponible is None:
            logger.error("No se encontró el estatus 'Disponible' para consultar horarios.")
            return [], True

        configuracion_pagina = ConfiguracionPagina.query.filter_by(idEmpresa=id_empresa).first()
        dias_adelante = configuracion_pagina.diasDisponibilidad if configuracion_pagina else DIAS_ADELANTE
        especialistas, servicios = filtros if filtros is not None else obtener_filtros(id_empresa)
        nombres = {e["id"]: e["nombre"] for e in especialistas}
        if not nombres:
            return [], False

        # Los filtros se validan contra lo que existe: un valor inválido se ignora
        if id_usuario not in nombres:
            id_usuario = None
        servicio = None
        if id_usuario and id_producto:
            servicio = next((x for x in servicios.get(id_usuario, []) if x["id"] == id_producto), None)

        ids = [id_usuario] if id_usuario else list(nombres)
        ahora = ahora_local()
        hoy = ahora.date()

        # Se piden solo las columnas necesarias (no el objeto completo) para que el sitio
        # no dependa de columnas que no se usan aquí.
        citas = (
            db.session.query(
                Cita.idCita, Cita.idUsuario, Cita.fechaCita, Cita.horaCita,
                Cita.duracion, Cita.cupoMaximo, Cita.idProducto,
            )
            .filter(
                Cita.idEmpresa == id_empresa,
                Cita.idUsuario.in_(ids),
                Cita.idEstatus == id_disponible,
                Cita.cupoOcupado < Cita.cupoMaximo,   # todavía hay lugar
                Cita.idCitaMaestra.is_(None),         # no es continuación de otra reserva
                Cita.fechaCita >= hoy,
                Cita.fechaCita <= hoy + timedelta(days=dias_adelante),
                or_(
                    Cita.fechaCita > hoy,
                    and_(Cita.fechaCita == hoy, Cita.horaCita >= ahora.time()),
                ),
            )
            .order_by(Cita.fechaCita, Cita.horaCita, Cita.idUsuario)
            .all()
        )
        if servicio:
            citas = _filtrar_por_servicio(citas, servicio)

        # Con varios especialistas y sin filtrar por uno, cada horario muestra de quién es
        etiquetas = nombres if (not id_usuario and len(nombres) > 1) else None
        filas = [(c.idCita, c.fechaCita, c.horaCita, c.idUsuario) for c in citas]
        return agrupar_horarios(filas, ahora, etiquetas), False

    except Exception:
        db.session.rollback()
        logger.exception("Error consultando horarios de Sanación Alternativa.")
        return [], True


def _url_imagen_citanet(imagen):
    """URL absoluta de una imagen guardada en los archivos estáticos de CitaNet."""
    imagen = (imagen or "").strip()
    if imagen.startswith(("http://", "https://")):
        return imagen
    imagen = imagen.lstrip("/")
    if imagen.startswith("static/"):
        imagen = imagen[len("static/"):]
    return PUBLICIDAD_IMG_BASE + imagen


@app.template_global()
def url_imagen_producto(imagen):
    """Construye la URL pública de una imagen de producto."""
    imagen = (imagen or "").strip()
    if imagen and not imagen.startswith(("http://", "https://")):
        ruta = imagen.lstrip("/")
        if not ruta.startswith("static/") and "/" not in ruta:
            imagen = "img/productos/" + ruta
    return _url_imagen_citanet(imagen)


@app.template_filter("precio")
def precio(valor):
    if valor is None:
        return ""
    valor = float(valor)
    if valor == 0:
        return "Sin costo"
    return f"${valor:,.0f}" if valor.is_integer() else f"${valor:,.2f}"


@app.template_filter("duracion")
def duracion(minutos):
    if not minutos:
        return ""
    horas, minutos = divmod(int(minutos), 60)
    if horas and minutos:
        return f"{horas} h {minutos} min"
    if horas:
        return f"{horas} h"
    return f"{minutos} min"


def obtener_publicidad():
    """
    Anuncios vigentes que CitaNet muestra en su página: activos, validados por CitaNet,
    dentro de su vigencia y, o son de la empresa 1 (sin cargo), o su cargo ya está pagado
    (movCuenta ligado con saldo <= 0). Devuelve [] si algo falla para no tumbar el sitio.
    """
    try:
        hoy = ahora_local().date()
        filas = (
            db.session.query(Publicidad.idPublicidad, Publicidad.imagen,
                             Publicidad.descripcion, Publicidad.urlPublicidad)
            .outerjoin(movCuenta, Publicidad.idMovimiento == movCuenta.idMovimiento)
            .filter(
                Publicidad.activo.is_(True),
                Publicidad.valido_por_citanet.is_(True),
                or_(Publicidad.fechaInicioVigencia.is_(None), Publicidad.fechaInicioVigencia <= hoy),
                or_(Publicidad.fechaFinVigencia.is_(None), Publicidad.fechaFinVigencia >= hoy),
                or_(Publicidad.idEmpresa == ID_EMPRESA_CITANET, movCuenta.saldo <= 0),
            )
            .order_by(Publicidad.idPublicidad.desc())
            .limit(PUBLICIDAD_MAX)
            .all()
        )
        return [
            {
                "imagen": _url_imagen_citanet(f.imagen),
                "descripcion": f.descripcion or "",
                "url": f.urlPublicidad or "",
            }
            for f in filas if f.imagen
        ]
    except Exception:
        db.session.rollback()
        logger.exception("Error consultando la publicidad.")
        return []


def _nombre_publico(nombre):
    """'María Fernanda López Ruiz' -> 'María L.' (primer nombre y la inicial del último apellido)."""
    partes = (nombre or "").split()
    if not partes:
        return "Anónimo"
    if len(partes) == 1:
        return partes[0]
    return f"{partes[0]} {partes[-1][0].upper()}."


def obtener_resenas():
    """Reseñas visibles de la empresa de reseñas, de la más nueva a la más antigua."""
    try:
        filas = (
            db.session.query(Resena.estrellas, Resena.comentario, Resena.fecha,
                             Resena.nombreAutor, Cliente.nombreCliente)
            .outerjoin(Cliente, Resena.idCliente == Cliente.idCliente)
            .filter(Resena.idEmpresa == ID_EMPRESA_RESENAS, Resena.visible.is_(True))
            .order_by(Resena.fecha.desc(), Resena.hora.desc(), Resena.idResena.desc())
            .limit(RESENAS_MAX)
            .all()
        )
        return [
            {
                "estrellas": max(1, min(5, int(f.estrellas or 0))),
                "comentario": f.comentario or "",
                "autor": _nombre_publico(f.nombreCliente or f.nombreAutor),
                "fecha": f"{f.fecha.day} {NOMBRES_MESES[f.fecha.month - 1][:3]} {f.fecha.year}",
            }
            for f in filas
        ]
    except Exception:
        db.session.rollback()
        logger.exception("Error consultando las reseñas.")
        return []


# ----------------------------------------
# ACCESO DE CLIENTES (reutiliza las rutas de CitaNet)
# ----------------------------------------
_id_empresa_cache = None


def id_empresa_sitio():
    """idEmpresa de este sitio, resuelto por su slug (se guarda tras la primera consulta)."""
    global _id_empresa_cache
    if _id_empresa_cache is None:
        _id_empresa_cache = db.session.query(Empresa.idEmpresa).filter(Empresa.slug == SLUG_EMPRESA).scalar()
    return _id_empresa_cache


def _es_redireccion(r):
    return r.status_code in (301, 302, 303, 307, 308)


def _cliente_por_telefono(telefono, id_pais):
    """Mismo criterio que /validar_codigo_global de CitaNet para encontrar al cliente."""
    # CitaNet acaba de escribir en la BD: se cierra la transacción de lectura de esta
    # petición para no ver una copia anterior (MySQL REPEATABLE READ).
    db.session.rollback()
    q = Cliente.query.filter_by(telefono=telefono)
    if str(id_pais or "").isdigit():
        q = q.filter_by(idPais=int(id_pais))
    return q.first()


def _abrir_sesion(cliente, sesion_citanet):
    """Abre la sesión de este sitio y conserva la de CitaNet, que la reserva necesita."""
    session.clear()  # sesión nueva (evita reutilizar una anterior)
    session.permanent = True
    session["cliente"] = {"id": cliente.idCliente, "nombre": (cliente.nombreCliente or "").strip()}
    session["cn"] = sesion_citanet.cookies.get_dict()


@app.context_processor
def inyectar_cliente():
    """Deja `cliente` ({'id', 'nombre'}) disponible en las plantillas, o None."""
    return {"cliente": session.get("cliente")}


@app.post("/acceso/enviar_codigo")
def acceso_enviar_codigo():
    """Pide a CitaNet que mande el código por WhatsApp (/enviar_codigo), para login o alta."""
    d = request.get_json(silent=True) or {}
    modo = "alta" if d.get("modo") == "alta" else "login"
    payload = {
        "telefono": str(d.get("telefono", "")).strip(),
        "modo": modo,
        "canal": "whatsapp",
    }
    if modo == "login":
        # Igual que login_cliente.html (manda la empresa) y alta_cliente.html (no la manda)
        payload["idEmpresa"] = id_empresa_sitio()
    if d.get("idPais"):
        payload["idPais"] = d["idPais"]

    try:
        r = requests.post(f"{CITANET_INTERNAL_URL}/enviar_codigo", json=payload, timeout=15)
        data = r.json()
    except (requests.RequestException, ValueError):
        return jsonify(status="error", msg="No pudimos enviar el código. Intenta de nuevo."), 502
    return jsonify(data), r.status_code


@app.post("/acceso/validar_codigo")
def acceso_validar_codigo():
    """Valida el código en CitaNet (/validar_codigo_global) y abre la sesión del sitio."""
    d = request.get_json(silent=True) or {}
    telefono = str(d.get("telefono", "")).strip()
    payload = {"telefono": telefono, "idPais": d.get("idPais"), "codigo": str(d.get("codigo", "")).strip()}
    id_emp = id_empresa_sitio()

    s = requests.Session()
    try:
        r = s.post(f"{CITANET_INTERNAL_URL}/validar_codigo_global", json=payload, timeout=15)
        data = r.json()
        if not (r.ok and data.get("ok")):
            return jsonify(ok=False, error=data.get("error") or "Código incorrecto"), 400
        # La reserva de CitaNet exige idEmpresa en su sesión: se fija con su ruta existente
        r2 = s.get(f"{CITANET_INTERNAL_URL}/cliente/empresa_seleccionada/{id_emp}",
                   allow_redirects=False, timeout=10)
        if not _es_redireccion(r2):
            raise ValueError("empresa_seleccionada no respondió como se esperaba")
    except (requests.RequestException, ValueError):
        logger.exception("Error validando código en CitaNet")
        return jsonify(ok=False, error="No pudimos validar el código. Intenta de nuevo."), 502

    cliente = _cliente_por_telefono(telefono, d.get("idPais"))
    if not cliente:
        return jsonify(ok=False, error="No pudimos identificar tu cuenta."), 502
    _abrir_sesion(cliente, s)
    return jsonify(ok=True)


@app.post("/acceso/alta")
def acceso_alta():
    """Registra al cliente con la ruta de alta de CitaNet (/cliente/alta) y abre su sesión."""
    d = request.get_json(silent=True) or {}
    form = {k: str(d.get(k, "")).strip()
            for k in ("nombreCliente", "fechanac", "telefono", "correo", "codigo", "idPais")}

    s = requests.Session()
    try:
        r = s.post(f"{CITANET_INTERNAL_URL}/cliente/alta", params={"idEmpresa": id_empresa_sitio()},
                   data=form, allow_redirects=False, timeout=20)
    except requests.RequestException:
        logger.exception("Error en el alta contra CitaNet")
        return jsonify(ok=False, error="No pudimos completar el registro. Intenta de nuevo."), 502

    if not _es_redireccion(r):
        # CitaNet vuelve a pintar su formulario con el motivo en un <div class="alert ...">
        m = re.search(r'<div class="alert alert-(?:danger|success)[^"]*">\s*(.*?)\s*</div>', r.text or "", re.S)
        msg = unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""
        return jsonify(ok=False, error=msg or "No pudimos completar el registro."), 400

    cliente = _cliente_por_telefono(form["telefono"], form["idPais"])
    if not cliente:
        return jsonify(ok=False, error="No pudimos identificar tu cuenta."), 502
    _abrir_sesion(cliente, s)
    return jsonify(ok=True)


@app.post("/acceso/reservar")
def acceso_reservar():
    """Reserva con la misma ruta de CitaNet (/cliente/reservar_cita), usando la sesión de CitaNet."""
    cl, cn = session.get("cliente"), session.get("cn")
    if not cl or not cn:
        return jsonify(ok=False, sesion_expirada=True, error="Inicia sesión para reservar."), 401

    d = request.get_json(silent=True) or {}
    try:
        id_cita = int(d.get("idCita"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Horario inválido."), 400

    id_emp = id_empresa_sitio()
    relacion = ClienteEmpresa.query.filter_by(idCliente=cl["id"], idEmpresa=id_emp).first()
    if relacion and relacion.listaNegra:
        configuracion_whatsapp = ConfiguracionWhatsapp.query.filter_by(idEmpresa=id_emp).first()
        mensaje = "Para reservar, comunícate directamente con la empresa"
        if configuracion_whatsapp and configuracion_whatsapp.telefono:
            mensaje += f" al {configuracion_whatsapp.telefono}"
        return jsonify(ok=False, error=f"{mensaje}."), 403

    expirada = (jsonify(ok=False, sesion_expirada=True,
                        error="Tu sesión expiró. Inicia sesión de nuevo para reservar."), 401)

    s = requests.Session()
    s.cookies.update(cn)
    try:
        # Si el cliente aún no está vinculado a esta empresa, se vincula con la ruta de CitaNet
        if not ClienteEmpresa.query.filter_by(idCliente=cl["id"], idEmpresa=id_emp).first():
            rv = s.post(f"{CITANET_INTERNAL_URL}/cliente/vincular_empresa",
                        json={"idEmpresa": id_emp}, timeout=10)
            if rv.status_code != 200:
                return expirada

        t0 = datetime.now() - timedelta(seconds=10)   # CitaNet graba fechaSolicitud con datetime.now()
        r = s.post(f"{CITANET_INTERNAL_URL}/cliente/reservar_cita",
                   data={"idCita": id_cita, "paso": "confirmar", "cantidad": 1, "tipo": ""},
                   allow_redirects=False, timeout=30)
    except requests.RequestException:
        logger.exception("Error reservando en CitaNet")
        return jsonify(ok=False, error="No pudimos reservar. Intenta de nuevo."), 502

    if _es_redireccion(r):
        if "mis_citas" in r.headers.get("Location", ""):
            return jsonify(ok=False, error="Ya tienes una reserva en este horario."), 409
        return expirada   # CitaNet no reconoció la sesión (validar_acceso)

    # La respuesta de CitaNet es HTML; se confirma con la propia reserva en la BD
    db.session.rollback()
    reserva = CitaCliente.query.filter(
        CitaCliente.idCita == id_cita,
        CitaCliente.idCliente == cl["id"],
        CitaCliente.fechaSolicitud >= t0,
    ).first()
    if reserva:
        return jsonify(ok=True)

    m = re.search(r"alert\('([^']*)'\)", r.text or "")
    return jsonify(ok=False, error=m.group(1) if m else "No pudimos reservar este horario."), 409


@app.post("/resenas/agregar")
def resenas_agregar():
    """Guarda una reseña. Con sesión se liga al cliente; sin sesión se guarda el nombre dado (o anónimo)."""
    d = request.get_json(silent=True) or {}

    if str(d.get("web", "")).strip():          # campo trampa para bots: se finge éxito y no se guarda
        return jsonify(ok=True)

    try:
        estrellas = int(d.get("estrellas"))
    except (TypeError, ValueError):
        estrellas = 0
    if not 1 <= estrellas <= 5:
        return jsonify(ok=False, error="Elige una calificación de 1 a 5 estrellas."), 400

    comentario = str(d.get("comentario", "")).strip()
    if len(comentario) < RESENA_MIN_CARS:
        return jsonify(ok=False, error="Escribe tu comentario."), 400
    if len(comentario) > RESENA_MAX_CARS:
        return jsonify(ok=False, error=f"El comentario no puede pasar de {RESENA_MAX_CARS} caracteres."), 400

    ahora_seg = time.time()
    if ahora_seg - float(session.get("ult_resena", 0) or 0) < RESENA_ESPERA_SEG:
        return jsonify(ok=False, error="Espera un momento antes de enviar otra reseña."), 429

    cl = session.get("cliente")
    id_cliente = cl["id"] if cl else None
    nombre = None if cl else (str(d.get("nombre", "")).strip()[:80] or None)

    ahora = ahora_local()
    try:
        db.session.add(Resena(
            idEmpresa=ID_EMPRESA_RESENAS,
            idUsuario=ID_USUARIO_RESENA,
            idCliente=id_cliente,
            nombreAutor=nombre,
            fecha=ahora.date(),
            hora=ahora.time().replace(microsecond=0),
            comentario=comentario,
            estrellas=estrellas,
            visible=True,
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("No se pudo guardar la reseña.")
        return jsonify(ok=False, error="No pudimos guardar tu reseña. Intenta de nuevo."), 500

    session["ult_resena"] = ahora_seg
    return jsonify(ok=True)


@app.post("/salir")
def salir():
    session.clear()
    return redirect(url_for("index"))


# ----------------------------------------
# RUTAS
# ----------------------------------------
@app.errorhandler(404)
def page_not_found(e):
    try:
        return render_template("404.html"), 404
    except Exception:
        return "Página no encontrada", 404


@app.route("/")
@app.route("/index")
def index():
    id_empresa = id_empresa_sitio()
    configuracion_pagina = ConfiguracionPagina.query.filter_by(idEmpresa=id_empresa).first() if id_empresa else None
    filtros = obtener_filtros(id_empresa)
    especialistas, servicios = filtros
    horarios_por_dia, error_horarios = obtener_horarios(filtros=filtros)
    productos = (
        Producto.query
        .filter_by(idEmpresa=id_empresa, activo=True)
        .order_by(Producto.nombre)
        .all()
    )
    paises = []
    if not session.get("cliente"):
        try:   # lista de países para el alta (la misma que usa CitaNet)
            paises = Pais.query.filter_by(activo=True).order_by(Pais.nombre).all()
        except Exception:
            db.session.rollback()
            logger.exception("No se pudo cargar la lista de países.")
    return render_template(
        "index.html",
        productos=productos,
        horarios_por_dia=horarios_por_dia,
        error_horarios=error_horarios,
        especialistas=especialistas,
        servicios_por_especialista=servicios,
        paises=paises,
        publicidad=obtener_publicidad(),
        resenas=obtener_resenas(),
        configuracion_pagina=configuracion_pagina,
    )


@app.get("/horarios")
def horarios_filtrados():
    """Horarios filtrados por especialista y servicio; devuelve el HTML de la lista de días."""
    id_usuario = request.args.get("usuario", type=int)
    id_producto = request.args.get("producto", type=int)
    horarios_por_dia, error_horarios = obtener_horarios(id_usuario, id_producto)
    html = render_template(
        "_horarios.html",
        horarios_por_dia=horarios_por_dia,
        error_horarios=error_horarios,
        filtro_activo=bool(id_usuario),
    )
    return jsonify(html=html)


if __name__ == "__main__":
    # Solo para pruebas locales; en el servidor lo ejecuta Gunicorn (app:app)
    app.run(host="0.0.0.0", port=5000)

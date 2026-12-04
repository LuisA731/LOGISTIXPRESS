"""Inventario: stock, catálogo y movimientos."""
from __future__ import annotations

from ..dependencias import registrar_bitacora
from ..db import BaseDatos
from ..errores import ErrorNegocio
from ..seguridad import UsuarioSesion
from .base import RepositorioBase

MOTIVOS_ENTRADA = {"RECEPCION", "DEVOLUCION_CLIENTE", "AJUSTE"}
MOTIVOS_SALIDA = {
    "VENTA", "REDISTRIBUCION", "SUCURSAL", "DEVOLUCION_PROVEEDOR",
    "MERMA", "AJUSTE",
}
DESTINO_POR_MOTIVO = {
    "VENTA": "CLIENTE",
    "REDISTRIBUCION": "REDISTRIBUIDOR",
    "SUCURSAL": "SUCURSAL",
    "DEVOLUCION_PROVEEDOR": "PROVEEDOR",
    "MERMA": "MERMA",
    "AJUSTE": "AJUSTE",
}


class RepositorioInventario(RepositorioBase):
    def __init__(self, bd: BaseDatos, rol_bd: str):
        super().__init__(bd, rol_bd)

    def stock(self) -> list[dict]:
        with self.cursor() as cur:
            cur.execute(
                """
                SELECT p.id AS producto_id,
                       p.sku,
                       p.nombre,
                       COALESCE((SELECT SUM(s.cantidad) FROM almacen.stock s
                                  WHERE s.producto_id = p.id), 0)::int AS stock_total,
                       p.stock_minimo,
                       (SELECT COUNT(*) FROM almacen.stock s
                         WHERE s.producto_id = p.id AND s.cantidad > 0)::int
                         AS numero_ubicaciones,
                       (SELECT MIN(l.caducidad) FROM almacen.lotes l
                         WHERE l.producto_id = p.id
                           AND l.cantidad > 0
                           AND l.caducidad >= CURRENT_DATE) AS proximo_vencimiento
                FROM almacen.productos p
                WHERE p.activo = TRUE
                ORDER BY p.nombre
                """
            )
            filas = list(cur.fetchall())
        for fila in filas:
            fila["bajo_minimo"] = fila["stock_total"] <= fila["stock_minimo"]
        return filas

    def catalogo(self) -> dict:
        with self.cursor() as cur:
            cur.execute(
                """
                SELECT id, sku, nombre,
                       peso_kg::float8 AS peso_kg,
                       volumen_m3::float8 AS volumen_m3,
                       stock_minimo
                FROM almacen.productos
                WHERE activo = TRUE
                ORDER BY nombre
                """
            )
            productos = list(cur.fetchall())
            cur.execute(
                """
                SELECT id, codigo, pasillo, rack, nivel, tipo_zona, activo
                FROM almacen.ubicaciones
                WHERE activo = TRUE
                ORDER BY orden_picking
                """
            )
            ubicaciones = list(cur.fetchall())
        return {"productos": productos, "ubicaciones": ubicaciones}

    def stock_ubicaciones(self, producto_id: int) -> list[dict]:
        with self.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.codigo, u.pasillo, u.rack, u.nivel, u.tipo_zona,
                       COALESCE(s.cantidad, 0)::int AS cantidad
                FROM almacen.ubicaciones u
                LEFT JOIN almacen.stock s
                       ON s.ubicacion_id = u.id AND s.producto_id = %s
                WHERE u.activo = TRUE
                ORDER BY u.orden_picking
                """,
                (producto_id,),
            )
            return list(cur.fetchall())

    def movimientos(self, limite: int = 80) -> list[dict]:
        with self.cursor() as cur:
            cur.execute(
                """
                SELECT m.id,
                       p.nombre AS producto,
                       p.sku,
                       u.codigo AS ubicacion,
                       m.tipo,
                       m.cantidad,
                       m.motivo,
                       m.destino_tipo,
                       m.destino_nombre,
                       m.referencia,
                       m.comentario,
                       au.nombre AS autorizado_por,
                       us.nombre AS usuario,
                       m.fecha
                FROM almacen.movimientos m
                JOIN almacen.productos p ON p.id = m.producto_id
                JOIN almacen.ubicaciones u ON u.id = m.ubicacion_id
                LEFT JOIN seguridad.usuarios us ON us.id = m.usuario_id
                LEFT JOIN seguridad.usuarios au ON au.id = m.autorizado_por
                ORDER BY m.fecha DESC, m.id DESC
                LIMIT %s
                """,
                (limite,),
            )
            return list(cur.fetchall())

    def traslados(self, limite: int = 80) -> list[dict]:
        with self.cursor() as cur:
            cur.execute(
                """
                SELECT t.id, p.nombre AS producto, t.cantidad,
                       o.codigo AS origen, d.codigo AS destino,
                       u.nombre AS usuario, t.comentario, t.fecha
                FROM almacen.traslados t
                JOIN almacen.productos p ON p.id = t.producto_id
                JOIN almacen.ubicaciones o ON o.id = t.ubicacion_origen_id
                JOIN almacen.ubicaciones d ON d.id = t.ubicacion_destino_id
                LEFT JOIN seguridad.usuarios u ON u.id = t.usuario_id
                ORDER BY t.fecha DESC, t.id DESC
                LIMIT %s
                """,
                (limite,),
            )
            return list(cur.fetchall())

    def registrar_traslado(
        self,
        *,
        producto_id: int,
        cantidad: int,
        ubicacion_origen_id: int,
        ubicacion_destino_id: int,
        comentario: str | None,
        usuario: UsuarioSesion,
    ) -> dict:
        if ubicacion_origen_id == ubicacion_destino_id:
            raise ValueError("La ubicación de origen y destino deben ser distintas.")
        with self.cursor() as cur:
            cur.execute(
                """
                SELECT id, codigo, activo FROM almacen.ubicaciones
                WHERE id = ANY(%s)
                """,
                ([ubicacion_origen_id, ubicacion_destino_id],),
            )
            ubicaciones = {fila["id"]: fila for fila in cur.fetchall()}
            if len(ubicaciones) != 2:
                raise ValueError("La ubicación de origen o destino no existe.")
            if not all(fila["activo"] for fila in ubicaciones.values()):
                raise ValueError("La ubicación de origen o destino está inactiva.")
            cur.execute(
                """
                SELECT cantidad FROM almacen.stock
                WHERE producto_id = %s AND ubicacion_id = %s
                """,
                (producto_id, ubicacion_origen_id),
            )
            stock = cur.fetchone()
            if stock is None or stock["cantidad"] < cantidad:
                raise ValueError(
                    "No hay stock suficiente en la ubicación de origen para el traslado."
                )
            cur.execute(
                """
                INSERT INTO almacen.traslados
                    (producto_id, cantidad, ubicacion_origen_id,
                     ubicacion_destino_id, usuario_id, comentario)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (producto_id, cantidad, ubicacion_origen_id, ubicacion_destino_id,
                 usuario.id, comentario),
            )
            traslado_id = cur.fetchone()["id"]
            referencia = f"TRASLADO-{traslado_id}"
            destino_codigo = ubicaciones[ubicacion_destino_id]["codigo"]
            cur.execute(
                """
                INSERT INTO almacen.movimientos
                    (producto_id, ubicacion_id, tipo, cantidad, usuario_id,
                     motivo, destino_tipo, destino_nombre, referencia, comentario)
                VALUES (%s, %s, 'SALIDA', %s, %s,
                        'TRASLADO', 'INTERNO', %s, %s, %s)
                """,
                (producto_id, ubicacion_origen_id, cantidad, usuario.id,
                 destino_codigo, referencia, comentario or "Traslado interno"),
            )
            cur.execute(
                """
                INSERT INTO almacen.movimientos
                    (producto_id, ubicacion_id, tipo, cantidad, usuario_id,
                     motivo, destino_tipo, destino_nombre, referencia, comentario)
                VALUES (%s, %s, 'ENTRADA', %s, %s,
                        'TRASLADO', 'INTERNO', %s, %s, %s)
                """,
                (producto_id, ubicacion_destino_id, cantidad, usuario.id,
                 destino_codigo, referencia, comentario or "Traslado interno"),
            )
            registrar_bitacora(
                cur, usuario, "TRASLADO_INVENTARIO", entidad="traslado",
                entidad_id=traslado_id,
                detalle={"producto_id": producto_id, "cantidad": cantidad,
                         "origen": ubicaciones[ubicacion_origen_id]["codigo"],
                         "destino": ubicaciones[ubicacion_destino_id]["codigo"]},
            )
        return next(
            (fila for fila in self.traslados(1) if fila["id"] == traslado_id),
            None,
        )

    def registrar_movimiento(
        self,
        *,
        producto_id: int,
        ubicacion_id: int,
        tipo: str,
        cantidad: int,
        motivo: str,
        destino_tipo: str | None,
        destino_nombre: str | None,
        referencia: str | None,
        comentario: str | None,
        usuario: UsuarioSesion,
    ) -> dict:
        if tipo == "ENTRADA":
            if motivo not in MOTIVOS_ENTRADA:
                raise ErrorNegocio(
                    "Una entrada debe indicar un motivo válido: RECEPCION, "
                    "DEVOLUCION_CLIENTE o AJUSTE.",
                    400,
                )
            if motivo == "AJUSTE" and usuario.rol != "admin":
                raise ErrorNegocio(
                    "Solo Administración puede registrar ajustes de inventario.", 403
                )
            destino_tipo = None
            destino_nombre = None
        else:
            if motivo not in MOTIVOS_SALIDA:
                raise ErrorNegocio(
                    "Una salida debe indicar un motivo válido: VENTA, "
                    "REDISTRIBUCION, SUCURSAL, DEVOLUCION_PROVEEDOR, MERMA o AJUSTE.",
                    400,
                )
            if motivo in {"MERMA", "AJUSTE"} and usuario.rol != "admin":
                raise ErrorNegocio(
                    "Solo Administración puede registrar mermas o ajustes de inventario.",
                    403,
                )
            esperado = DESTINO_POR_MOTIVO[motivo]
            if destino_tipo != esperado:
                raise ErrorNegocio(
                    f"El motivo {motivo} requiere destino {esperado}.", 400
                )
            if not (destino_nombre or "").strip():
                raise ErrorNegocio(
                    "Indica el destino de la salida (sucursal, redistribuidor, "
                    "cliente o proveedor).",
                    400,
                )
            if motivo not in {"MERMA", "AJUSTE"} and not (referencia or "").strip():
                raise ErrorNegocio(
                    "Indica una referencia para la salida (pedido, OC, guía o documento).",
                    400,
                )
            if motivo in {"MERMA", "AJUSTE"} and not (comentario or "").strip():
                raise ErrorNegocio(
                    "Una merma o ajuste requiere un comentario que explique la diferencia.",
                    400,
                )

        autorizado_por = usuario.id if motivo in {"MERMA", "AJUSTE"} else None
        with self.cursor() as cur:
            cur.execute(
                """
                INSERT INTO almacen.movimientos
                    (producto_id, ubicacion_id, tipo, cantidad, usuario_id,
                     motivo, destino_tipo, destino_nombre, referencia,
                     autorizado_por, comentario)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    producto_id, ubicacion_id, tipo, cantidad, usuario.id,
                    motivo, destino_tipo, destino_nombre, referencia,
                    autorizado_por, comentario,
                ),
            )
            movimiento_id = cur.fetchone()["id"]
            cur.execute(
                """
                SELECT m.id,
                       p.nombre AS producto,
                       p.sku,
                       u.codigo AS ubicacion,
                       m.tipo,
                       m.cantidad,
                       m.motivo,
                       m.destino_tipo,
                       m.destino_nombre,
                       m.referencia,
                       m.comentario,
                       au.nombre AS autorizado_por,
                       us.nombre AS usuario,
                       m.fecha
                FROM almacen.movimientos m
                JOIN almacen.productos p ON p.id = m.producto_id
                JOIN almacen.ubicaciones u ON u.id = m.ubicacion_id
                LEFT JOIN seguridad.usuarios us ON us.id = m.usuario_id
                LEFT JOIN seguridad.usuarios au ON au.id = m.autorizado_por
                WHERE m.id = %s
                """,
                (movimiento_id,),
            )
            movimiento = cur.fetchone()
            registrar_bitacora(
                cur, usuario, "MOVIMIENTO_INVENTARIO", entidad="movimiento",
                entidad_id=movimiento_id,
                detalle={
                    "producto": movimiento["producto"],
                    "tipo": tipo,
                    "cantidad": cantidad,
                    "ubicacion": movimiento["ubicacion"],
                    "motivo": motivo,
                    "destino": destino_nombre,
                    "referencia": referencia,
                },
            )
            return movimiento

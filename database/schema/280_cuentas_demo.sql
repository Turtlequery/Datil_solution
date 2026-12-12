-- 280: cuentas demo de solo lectura. Cada una refleja una cuenta principal: quien entra con ella ve lo mismo que esa
-- cuenta, pero la API le rechaza cualquier cambio (utils/decorators.py) y su segundo paso es siempre 000000.
-- Las cuentas se crean en R__cuentas_demo.sql, que corre en cada arranque.
SET search_path TO datil, public;

ALTER TABLE usuarios ADD COLUMN espejo_de INTEGER REFERENCES usuarios(id) ON DELETE CASCADE;
ALTER TABLE usuarios ADD CONSTRAINT ck_usuarios_espejo_no_propio CHECK (espejo_de IS NULL OR espejo_de <> id);
COMMENT ON COLUMN usuarios.espejo_de IS 'Cuenta demo: id de la cuenta principal que refleja en solo lectura (NULL = cuenta normal).';

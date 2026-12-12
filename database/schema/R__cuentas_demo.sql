-- R__: repetible (corre en cada arranque). Cuentas demo de solo lectura para mostrar Datil (portafolio, presentaciones).
--   demo-admin -> admin, demo-consultor -> consultor, demo-usuario -> usuario. Contrasena publica: demo. Segundo paso: 000000.
-- Solo se crean si existe la cuenta principal que reflejan; si ya existen, solo se vuelve a apuntar el reflejo.
-- La contrasena es publica a proposito: la cuenta no puede cambiar nada (ver 280_cuentas_demo.sql).
SET search_path TO datil, public;

INSERT INTO usuarios (usuario, nombre, contrasena_hash, rol, espejo_de)
SELECT d.usuario, d.nombre,
       'scrypt:32768:8:1$rrgUx0DR3EkY6WAe$fb599fcdaa3bcbc3ebeab76822c9098e99af253e0728fd539d4a56dad95be8c08684f5140610fbb6c82744c8c4aad1bf177319be7f46ee3fe77a0da1b217d148',
       p.rol, p.id
  FROM (VALUES ('demo-admin', 'Demo administrador', 'admin'),
               ('demo-consultor', 'Demo consultor', 'consultor'),
               ('demo-usuario', 'Demo usuario', 'usuario')) AS d(usuario, nombre, refleja)
  JOIN usuarios p ON p.usuario = d.refleja AND p.espejo_de IS NULL
ON CONFLICT (usuario) DO UPDATE SET espejo_de = EXCLUDED.espejo_de, rol = EXCLUDED.rol;

# API del catÃ¡logo

URL base: dominio del deployment Vercel. JSON UTF-8 salvo cargas multipart/ZIP. Errores: `{ "detail": "mensaje" }`. Fechas ISO-8601. Precio en ARS.

## API pÃºblica

Solo consulta productos `published`; borradores, pendientes y despublicados responden 404 y nunca aparecen en listados.

### `GET /api/public/categories`

`{ "items": [{"id":"bazar","slug":"bazar","name":"Bazar","productCount":12}] }`

### `GET /api/public/products?category=bazar&page=1&limit=24`

`category` opcional; paginaciÃ³n: `page >= 1`, `limit` de 1 a 100. Respuesta:

```json
{"items":[{"id":"uuid","name":"Jarro","price":12500,"category":{"id":"bazar","slug":"bazar","name":"Bazar"},"imageUrl":"https://catalogo.example/media/abc123/web","status":"published","createdAt":"2026-12-17T15:30:00+00:00","updatedAt":"2026-12-17T15:30:00+00:00"}],"page":1,"limit":24,"total":1,"pages":1}
```

### `GET /api/public/products/{id}`

Devuelve el mismo producto o 404. `imageUrl` es una ruta absoluta estable de API; el servidor comprueba el estado publicado antes de devolver la imagen desde el bucket privado. Al reemplazar una imagen cambia el identificador y el URL.

## API administrativa

Todas las rutas `/api/admin/*` salvo el inicio de sesiÃ³n requieren cookie de sesiÃ³n. Inicio de sesiÃ³n tiene lÃ­mite de intentos por IP persistido en PostgreSQL; la cookie estÃ¡ firmada, HttpOnly, Secure bajo HTTPS y SameSite Strict. Operaciones mutables validan el origen.

- `POST /api/admin/login` JSON `{ "password": "..." }`; establece la cookie.
- `POST /api/admin/logout`
- `GET /api/admin/session`
- `GET /api/admin/summary`
- `GET /api/admin/categories`
- `POST /api/admin/categories` JSON `{ "slug":"temporada", "name":"Temporada" }`
- `GET /api/admin/products?q=&category=&status=&sort=&page=&limit=`; `sort`: `manual`, `name`, `price_asc`, `price_desc`, `created`, `updated`.
- `POST /api/admin/images/upload-ticket` JSON `{ "name":"foto.jpg", "type":"image/jpeg", "size":45000 }`; devuelve `key`, `uploadUrl`, `token`, `tusEndpoint` y `bucket`. Hasta 6 MiB: PUT a `uploadUrl`, token en query si falta. Más de 6 MiB: TUS `POST tusEndpoint` con `Tus-Resumable: 1.0.0`, `Upload-Length`, `Upload-Metadata` (base64 UTF-8 de `bucketName`, `objectName`, `contentType`, `cacheControl`), `x-signature: token`; después PATCH a `Location` con `Upload-Offset` y `Content-Type: application/offset+octet-stream`. Los fragmentos son de 6 MiB; el cliente de la interfaz reintenta desde el offset devuelto.
- `POST /api/admin/images/check` JSON `{ "digests":["sha256 hex..."] }` busca duplicados exactos existentes.
- `GET /api/admin/images/{id}` devuelve miniatura solo con sesiÃ³n.
- `POST /api/admin/products` multipart: `name`, `price`, `category_id`, `status`, `image_key` (ticket ya subido; `image` multipart todavÃ­a admitida para fotos pequeÃ±as).
- `PATCH /api/admin/products/{id}` multipart opcional: `name`, `price`, `category_id`, `status`, `image_key`/`image`.
- `POST /api/admin/products/{id}/duplicate`; crea borrador.
- `GET /api/admin/products/{id}/history`
- `DELETE /api/admin/products/{id}`
- `POST /api/admin/products/bulk` JSON `{ "ids":[...], "action":"publish" }`; acciones `category` (valor slug), `publish`, `unpublish`, `delete`.
- `POST /api/admin/products/reorder` JSON `{ "ids":[...] }`.
- `GET /api/admin/export?category=bazar` exporta metadatos JSON. No incluye fotos binarias.
- `POST /api/admin/import` multipart `file` JSON compatible; inserta IDs nuevos como pendientes y rechaza colisiones. No recupera imÃ¡genes; para recuperaciÃ³n completa usÃ¡ ZIP.
- `GET /api/admin/backup` descarga ZIP integral `catalog-backup-v2` con imÃ¡genes, productos, categorÃ­as, estados e historial.
- `POST /api/admin/images/upload-ticket` admite tambiÃ©n `{ "type":"application/zip", "size":..., "purpose":"backup" }` para preparar una carga de respaldo.
- `POST /api/admin/restore` JSON `{ "key":"incoming/backups/...zip", "confirm":"RESTAURAR CATÃLOGO" }`. Valida el ZIP y reemplaza todo el catÃ¡logo en una transacciÃ³n. Usar solo desde la interfaz, tras respaldo previo.

Los archivos de Storage son privados y solo el backend usa la clave de servicio. La respuesta pÃºblica de imagen actÃºa como URL estable de proxy; el bucket no expone URLs pÃºblicas directas.

## Consumo desde la web comercial

```js
const base = "https://catalogo.example";
const response = await fetch(`${base}/api/public/products?category=bazar&page=1&limit=24`);
if (!response.ok) throw new Error("No se pudo cargar el catÃ¡logo");
const { items, pages } = await response.json();
```

No incluir `SUPABASE_SERVICE_ROLE_KEY`, `DATABASE_URL`, `ADMIN_PASSWORD` ni `SESSION_SECRET` en el cliente. El catÃ¡logo se actualiza en cada lectura; el sitio no necesita importar copias del catÃ¡logo.

### Caché pública de imágenes
`/media/{image_id}/web` y `/thumb` exigen que la imagen esté asociada a un producto publicado y devuelven `Cache-Control: public, max-age=31536000, s-maxage=31536000, immutable`. Cada reemplazo crea un ID/ruta nueva. `GET /api/admin/images/{id}` sigue siendo autenticado y `private, no-store`.

### Respaldo automático Vercel
Vercel Schedules ejecuta diariamente `GET /api/cron/full-backup` a las 04:00 UTC (jitter de la plataforma). Configurá `CRON_SECRET` (16+ caracteres) en Vercel; la ruta requiere `Authorization: Bearer <CRON_SECRET>`. Escribe ZIP integral en el bucket privado y conserva hasta siete. Las copias comparten proyecto Supabase con los originales: descargá una copia fuera del proyecto para cubrir una pérdida del mismo.

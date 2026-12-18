"""One-time, additive migration from the earlier local v1 SQLite catalog to Supabase."""
import json, os, sqlite3
from pathlib import Path

SOURCE=Path(os.getenv("LEGACY_SQLITE_PATH","data/catalog.db")).resolve()
if not SOURCE.is_file(): raise SystemExit(f"No existe la base anterior: {SOURCE}")

import app as target

old=sqlite3.connect(SOURCE)
old.row_factory=sqlite3.Row
categories=[dict(r) for r in old.execute("SELECT * FROM categories ORDER BY position")]
images=[dict(r) for r in old.execute("SELECT * FROM images")]
products=[dict(r) for r in old.execute("SELECT * FROM products")]
history=[dict(r) for r in old.execute("SELECT * FROM history ORDER BY id")]

# Preflight all source files and conflicting IDs before any cloud writes.
for image in images:
    for variant in ("original","web","thumb"):
        if not Path(image[variant]).is_file(): raise SystemExit(f"Falta el archivo de imagen: {image[variant]}")
with target.db() as c:
    existing={r["id"] for r in c.execute("SELECT id FROM products")}
    collisions=existing.intersection(r["id"] for r in products)
    if collisions: raise SystemExit(f"La base destino ya contiene {len(collisions)} IDs de productos. No se migró nada.")

image_map={}
for image in images:
    original=Path(image["original"]).read_bytes()
    prepared=target.process_image(original)
    image_map[image["id"]]=prepared

with target.db() as c:
    for category in categories:
        c.execute("INSERT OR IGNORE INTO categories(id,slug,name,position) VALUES(?,?,?,?)",(category["id"],category["slug"],category["name"],category["position"]))
    for prepared in image_map.values():
        c.execute("INSERT OR IGNORE INTO images(id,digest,original,web,thumb) VALUES(?,?,?,?,?)",(prepared["id"],prepared["digest"],prepared["original"],prepared["web"],prepared["thumb"]))
    for product in products:
        migrated=dict(product)
        migrated["image_id"]=image_map[product["image_id"]]["id"] if product["image_id"] else None
        c.execute("INSERT INTO products(id,name,price,category_id,image_id,status,position,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",(migrated["id"],migrated["name"],migrated["price"],migrated["category_id"],migrated["image_id"],migrated["status"],migrated["position"],migrated["created_at"],migrated["updated_at"]))
    for entry in history:
        try: snapshot=json.loads(entry["snapshot"])
        except (TypeError,ValueError): snapshot={"legacySnapshot":entry["snapshot"]}
        if snapshot.get("image_id") in image_map: snapshot["image_id"]=image_map[snapshot["image_id"]]["id"]
        c.execute("INSERT INTO history(product_id,action,at,snapshot) VALUES(?,?,?,%s::jsonb)",(entry["product_id"],entry["action"],entry["at"],json.dumps(snapshot,default=str)))

old.close()
print(f"Migración finalizada: {len(products)} productos, {len(images)} imágenes, {len(categories)} categorías y {len(history)} eventos.")

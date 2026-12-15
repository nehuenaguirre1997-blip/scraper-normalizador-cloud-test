-- Migración aditiva: conserva los productos existentes y crea observaciones por mercado.
-- Ejecutar en Supabase SQL Editor. Es idempotente y puede repetirse para aplicar permisos.
-- No modifica ni borra public.productos.

create table if not exists public.observaciones_productos (
    ean text not null,
    mercado text not null,
    dominio_origen text not null,
    tienda text,
    nombre text,
    marca text,
    cat1 text,
    cat2 text,
    precio numeric,
    moneda text,
    url text,
    scraped_at timestamptz,
    created_at timestamptz not null default now(),
    constraint observaciones_productos_pk
        primary key (ean, mercado, dominio_origen)
);

create index if not exists observaciones_productos_mercado_ean_idx
    on public.observaciones_productos (mercado, ean);

create index if not exists observaciones_productos_dominio_idx
    on public.observaciones_productos (dominio_origen);

comment on table public.observaciones_productos is
    'Última observación por EAN, mercado y dominio. No reemplaza el catálogo principal public.productos.';

-- El pipeline de scraping necesita leer y hacer upsert de observaciones.
-- SUPABASE_KEY debe corresponder al rol service_role (no publicar esa clave).
grant select, insert, update
    on table public.observaciones_productos
    to service_role;

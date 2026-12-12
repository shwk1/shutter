# Shutter `v1.0.1 "Sora"` — Neo-Win98 Wallpaper Slideshow & Transitions Controller

App de escritorio **Python + PySide6 (Qt6)** con estética **Neo-Win98** para gobernar en vivo el plugin de KDE Plasma 6 `org.nixos.neowin98.wallpaper` sin sobrecargar `kabe98`.

## Características principales

- **19 transiciones** (18 animaciones + corte instantáneo) con 4 modos (`single`, `random_all`, `random_pool`, `cycle_pool`) y vista previa interactiva a 60 fps independiente de `AnimationDurationFactor`.
- **Sincronización en vivo vía `inotify`** (`<20 ms` de latencia, cero forks en reposo) con escritura atómica de `config.json` / `command.json` y recuperación automática ante configuración dañada.
- **Control por monitor** (`Screen.name` con respaldo por resolución `WxH`), **playlists con filtros/globs** y **horarios Día/Noche** (incluyendo rangos nocturnos).

## Cómo ejecutarlo en NixOS

```bash
./shutter.sh
```

Opciones CLI (con *fast-path* instantáneo `<10 ms` en `shutter.sh` para atajos globales de Plasma; acepta `--command` y `--monitor` en cualquier orden):
- `./shutter.sh --command next` (siguiente fondo en todos los monitores)
- `./shutter.sh --command next --monitor DP-1` (solo en un monitor)
- `./shutter.sh --command pause` / `--command resume` / `--command reload`
- `./shutter.sh --theme light|dark|auto`
- `./shutter.sh --version`

## Rutas XDG

- **Configuración en vivo:** `~/.config/shutter/config.json`
- **Comandos en vivo al plugin:** `~/.config/shutter/command.json`

## Activar las transiciones en Plasma 6

Los cambios del plugin están en `/home/shwki/nixos-config/modules/plasma-wallpaper-win98/`. Aplica tu configuración de NixOS (`sudo nixos-rebuild switch`) y reinicia `plasma-plasmashell` cuando quieras activar las capas A/B y la lectura en vivo de Shutter.

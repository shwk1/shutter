# Shutter `v0.2.0 "Skibidi"` — Neo-Win98 Wallpaper Slideshow & Transitions Controller

App de escritorio **Python + PySide6 (Qt6)** con estética **Neo-Win98** para gobernar en vivo el plugin de KDE Plasma 6 `org.nixos.neowin98.wallpaper` sin sobrecargar `kabe98`.

## Cómo ejecutarlo en NixOS

```bash
./shutter.sh
```

Opciones CLI (con *fast-path* instantáneo `<10 ms` en `shutter.sh` para atajos globales de Plasma):
- `./shutter.sh --command next` (siguiente fondo en todos los monitores)
- `./shutter.sh --command next --monitor 1920x1200` (solo en un monitor)
- `./shutter.sh --command pause` / `--command resume` / `--command reload`
- `./shutter.sh --theme light|dark|auto`

## Rutas XDG

- **Configuración en vivo:** `~/.config/shutter/config.json`
- **Comandos en vivo al plugin:** `~/.config/shutter/command.json`

## Activar las transiciones en Plasma 6

Los cambios del plugin están en `/home/shwki/nixos-config/modules/plasma-wallpaper-win98/`. Aplica tu configuración de NixOS / Home Manager cuando quieras activar las capas A/B y la lectura en vivo de Shutter.

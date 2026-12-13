# Shutter `v1.1.0 "Hikari"` — Neo-Win98 Wallpaper Slideshow & Transitions Controller

Shutter controla en vivo el plugin de fondos de KDE Plasma 6 `org.nixos.neowin98.wallpaper`. Está escrito en **Python** con **PySide6 (Qt6)** y usa la estética **Neo-Win98**.

## Capacidades

- **19 transiciones:** incluye 18 animaciones y corte instantáneo en 4 modos (`single`, `random_all`, `random_pool`, `cycle_pool`). Su vista previa corre a 60 fps sin depender de `AnimationDurationFactor`.
- **Sincronización vía `inotify`:** aplica cambios en menos de 20 ms sin procesos en reposo. Escribe `config.json` y `command.json` de forma atómica y respalda archivos dañados antes de restaurar valores por defecto.
- **Monitores, playlists y horarios:** asigna reglas por conector (`Screen.name`) o resolución (`WxH`), filtra fondos con texto o comodines (`*`, `?`) y alterna horarios diurnos y nocturnos.
- **Verificación de Plasma e integración de escritorio:** detecta al abrir si algún monitor volvió a `org.kde.image`, permite reactivar `org.nixos.neowin98.wallpaper` en un clic e incluye icono SVG Neo-Win98 (`assets/shutter.svg`).

## Uso en NixOS

```bash
./shutter.sh
```

El lanzador `shutter.sh` ejecuta `--command` en menos de 10 ms para atajos globales de Plasma y acepta `--command` y `--monitor` en cualquier orden:

- `./shutter.sh --command next`: avanza al siguiente fondo en todos los monitores.
- `./shutter.sh --command next --monitor DP-1`: avanza al siguiente fondo solo en `DP-1`.
- `./shutter.sh --command pause` | `resume` | `reload`: pausa, reanuda o recarga el plugin.
- `./shutter.sh --theme light|dark|auto`: selecciona el tema visual.
- `./shutter.sh --version`: muestra la versión instalada.

## Rutas XDG

- **Configuración:** `~/.config/shutter/config.json`
- **Comandos en vivo:** `~/.config/shutter/command.json`

## Activación del plugin en Plasma 6

El código del plugin vive en `~/nixos-config/modules/plasma-wallpaper-win98/`. Aplica tu configuración con `sudo nixos-rebuild switch` y reinicia `plasma-plasmashell` para activar las capas A/B y la lectura en vivo.

---

## Licencia

[MIT](LICENSE) © 2026 shwk1

# Shutter `v1.1.0 "Hikari"`

Controlador de escritorio en Python (PySide6) para gestionar el slideshow de fondos de pantalla de **KDE Plasma 6** cuando se utiliza el plugin `org.nixos.neowin98.wallpaper`. Permite configurar carpetas, intervalos, transiciones y reglas por monitor u horario, además de controlar la reproducción en vivo sin dejar procesos residentes en segundo plano.

![Shutter, tema claro](docs/img/shutter-light.png)

## Qué permite configurar

- **Rotación:** carpeta de fondos, intervalo, modo de ajuste, orden aleatorio e imagen de respaldo.
- **Transiciones:** 18 animaciones más corte directo, con vista previa integrada y selección fija, aleatoria o cíclica.
- **Monitores:** reglas independientes por conector (por ejemplo `DP-1`) o por resolución.
- **Playlists y horarios:** filtros por nombre o comodines, junto a horarios diferenciados de día y noche.
- **Rendimiento:** pausa automática de GIF y video al haber ventanas maximizadas y silencio forzado para fondos de video.

Al iniciar, verifica si algún monitor volvió al fondo estándar de Plasma (`org.kde.image`) y ofrece reactivar el plugin directamente.

![Shutter, tema oscuro](docs/img/shutter-dark.png)

## Requisitos y alcance

- **Plugin requerido:** funciona exclusivamente junto a `org.nixos.neowin98.wallpaper`. Ese plugin reside en [`nixos-config`](https://github.com/shwk1/nixos-config) (`modules/plasma-wallpaper-win98/`) y aún no está publicado en su rama principal.
- **Entorno:** probado en **NixOS** con **KDE Plasma 6** en Wayland.
- **Dependencias:** Python 3.12 y [`uv`](https://github.com/astral-sh/uv). En NixOS, el `flake.nix` del repositorio provee las librerías del sistema.

## Uso

```bash
./shutter.sh
```

Para atajos globales de Plasma 6, el lanzador incluye una ruta rápida en Bash (`<10 ms`, sin iniciar Python) para enviar órdenes en vivo:

```bash
./shutter.sh --command next               # siguiente fondo en todos los monitores
./shutter.sh --command next --monitor DP-1
./shutter.sh --command pause              # también: resume, reload
./shutter.sh --theme light                # light, dark o auto
./shutter.sh --version
```

## Comunicación con el plugin

Shutter no ejecuta ningún daemon propio. Intercambia estado mediante dos archivos que el plugin observa con `inotify`:

- `~/.config/shutter/config.json`: configuración persistente.
- `~/.config/shutter/command.json`: órdenes en vivo (`next`, `pause`, `resume`, `reload`).

Ambas escrituras son atómicas. Si `config.json` aparece corrupto, Shutter guarda un respaldo antes de restaurar los valores por defecto.

## Ecosistema relacionado

Forma parte de la suite Neo-Win98 para Plasma 6 junto a [`kabe98`](https://github.com/shwk1/kabe98) (descarga y escalado GPU de fondos hacia `~/Pictures/Wallpapers`) y [`nixos-config`](https://github.com/shwk1/nixos-config).

---

## Licencia

[MIT](LICENSE) © 2026 shwk1

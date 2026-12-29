# Shutter `v1.1.0 "Hikari"`

Controlador de escritorio en Python (PySide6) para gestionar el slideshow de fondos de pantalla de KDE Plasma 6 cuando se utiliza el plugin `org.nixos.neowin98.wallpaper`. Permite configurar carpetas, intervalos, transiciones y reglas por monitor u horario, y controlar la reproducción en vivo.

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

- Solo funciona junto a `org.nixos.neowin98.wallpaper`. Ese plugin reside en [`nixos-config`](https://github.com/shwk1/nixos-config) (`modules/plasma-wallpaper-win98/`) y aún no está publicado en su rama principal.
- Probado en NixOS con KDE Plasma 6 en Wayland.
- Python 3.12 y [`uv`](https://github.com/astral-sh/uv). En NixOS, el `flake.nix` del repositorio provee las librerías del sistema.

## Uso

```bash
./shutter.sh
```

Para atajos globales de Plasma 6, `--command` envía órdenes en vivo sin abrir la interfaz ni pasar por `nix develop`. `next` y `reload` se resuelven solo en Bash; `pause` y `resume` sobre todos los monitores además guardan el estado en `config.json` con `python3`.

```bash
./shutter.sh --command next               # siguiente fondo en todos los monitores
./shutter.sh --command next --monitor DP-1
./shutter.sh --command pause              # también: resume, reload
```

Otras opciones:

```bash
./shutter.sh --theme light                # light, dark o auto
./shutter.sh --version
```

## Uso nativo en Shikiri (`shutterd`)

El repositorio incluye un daemon nativo en Rust (`daemon/`, paquete flake `.#shutterd`) que dibuja los fondos directamente sobre `zwlr_layer_shell_v1` (`Layer::Background`) en cada monitor sin depender de KDE ni Plasma.

1. Compila o instala el paquete desde el flake:

```bash
nix build .#shutterd
```

2. Añade `shutterd` al `autostart` de `~/.config/shikiri/config.toml` y **deja sin definir la clave `wallpaper` de Shikiri** (para que `swaybg` no compita por la capa de fondo):

```toml
# No definir `wallpaper = ...` aquí cuando usas shutterd.
autostart = [ ["shutterd"] ]
```

3. `shutterd` lee y recarga en vivo `~/.config/shutter/config.json` (editado con la interfaz de Shutter) y escucha comandos en `$XDG_RUNTIME_DIR/shutter.sock` (`0600`):

```bash
shutterd next [--monitor DP-1]
shutterd pause [--monitor DP-1]
shutterd resume [--monitor DP-1]
shutterd reload
shutterd set /ruta/a/imagen.png [--monitor DP-1]
shutterd status
```

**Alcance de esta primera versión de `shutterd`:**
- **Solo imágenes fijas** (PNG, JPEG, WebP, BMP; los GIF muestran únicamente el primer fotograma y los vídeos se omiten).
- **Solo corte (`none`) y fundido cruzado (`crossfade`)**: las demás transiciones (incluidos modos `cycle_pool`, `random_pool` o `random_all` con transiciones no implementadas) hacen fallback a `crossfade` y avisan una vez en el log.
- El entorno de desarrollo de Rust vive separado en `nix develop .#daemon` para que abrir la GUI (`./shutter.sh`) no exija descargar el compilador de Rust.

## Comunicación con el plugin (KDE Plasma)

En KDE Plasma, Shutter no ejecuta ningún daemon propio. Intercambia estado mediante dos archivos que el plugin observa con `inotify`:

- `~/.config/shutter/config.json`: configuración persistente.
- `~/.config/shutter/command.json`: órdenes en vivo (`next`, `pause`, `resume`, `reload`).

Ambas escrituras son atómicas. Si `config.json` aparece corrupto, Shutter guarda un respaldo antes de restaurar los valores por defecto.

## Ecosistema relacionado

Lo uso junto a [`kabe98`](https://github.com/shwk1/kabe98) (descarga y escalado GPU de fondos hacia `~/Pictures/Wallpapers`) y [`nixos-config`](https://github.com/shwk1/nixos-config).

---

## Licencia

[MIT](LICENSE) © 2026 shwk1

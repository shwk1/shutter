# Shutter `v1.1.0 "Hikari"`

Aplicación de escritorio para configurar el slideshow de fondos de pantalla de KDE Plasma 6 cuando se usa el plugin `org.nixos.neowin98.wallpaper`. Permite elegir la carpeta de fondos, el intervalo, las transiciones y reglas por monitor u horario, y controlar el plugin en vivo (siguiente fondo, pausar, recargar).

Está escrita en Python con PySide6 y usa el estilo Neo-Win98, en versión clara u oscura.

![Shutter, tema claro](docs/img/shutter-light.png)

## Qué permite configurar

- **Rotación**: carpeta de fondos, intervalo, modo de ajuste, orden aleatorio e imagen de respaldo.
- **Transiciones**: 18 animaciones más corte directo, con vista previa. Se puede usar una sola, una al azar o un ciclo entre varias.
- **Monitores**: reglas por conector (por ejemplo `DP-1`) o por resolución.
- **Playlists y horarios**: filtros por nombre o comodines, y fondos distintos para el día y la noche.
- **Rendimiento**: pausar GIF y video cuando hay ventanas maximizadas, y silenciar el audio de los fondos de video.

Al abrirse, revisa si algún monitor volvió al fondo estándar de Plasma (`org.kde.image`) y ofrece reactivar el plugin.

![Shutter, tema oscuro](docs/img/shutter-dark.png)

## Requisitos y limitaciones

- Solo sirve junto al plugin de fondos `org.nixos.neowin98.wallpaper`. Ese plugin vive en mi [nixos-config](https://github.com/shwk1/nixos-config) (`modules/plasma-wallpaper-win98/`) y todavía no está publicado en la rama principal.
- Probado en NixOS con Plasma 6 en Wayland.
- Python 3.12 y [uv](https://github.com/astral-sh/uv). En NixOS, el flake del repo trae las dependencias del sistema.

## Uso

```bash
./shutter.sh
```

El lanzador también acepta comandos rápidos, pensados para atajos globales de Plasma:

```bash
./shutter.sh --command next               # siguiente fondo en todos los monitores
./shutter.sh --command next --monitor DP-1
./shutter.sh --command pause              # también: resume, reload
./shutter.sh --theme light                # light, dark o auto
./shutter.sh --version
```

## Cómo se comunica con el plugin

Shutter no corre en segundo plano. Escribe dos archivos que el plugin vigila con `inotify`:

- `~/.config/shutter/config.json`: la configuración.
- `~/.config/shutter/command.json`: órdenes en vivo (siguiente, pausar, recargar).

Ambos se escriben de forma atómica. Si `config.json` está dañado, se guarda una copia antes de volver a los valores por defecto.

---

## Licencia

[MIT](LICENSE) © 2026 shwk1

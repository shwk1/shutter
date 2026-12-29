{
  description = "Shutter — Neo-Win98 Wallpaper Slideshow & Transitions Controller";

  inputs = {
    nixpkgs.url = "nixpkgs";
  };

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs {
        inherit system;
      };

      runtimeLibs = with pkgs; [
        stdenv.cc.cc.lib
        zlib
        zstd
        glib
        dbus
        fontconfig
        freetype
        libGL
        libGLU
        libglvnd
        libxkbcommon
        wayland
        libxcb
        xcbutil
        xcbutilimage
        xcbutilkeysyms
        xcbutilrenderutil
        xcbutilwm
        xcbutilcursor
        libx11
        libxext
        libxrender
        libxrandr
        libxfixes
        libxi
        libice
        libsm
        libkrb5
        e2fsprogs
        nss
        nspr
        expat
        libdrm
        mesa
        vulkan-loader
      ];
      shutterd = pkgs.rustPlatform.buildRustPackage {
        pname = "shutterd";
        version = "0.1.0";
        src = ./daemon;
        cargoLock.lockFile = ./daemon/Cargo.lock;
        meta = with pkgs.lib; {
          description = "Native Wayland layer-shell wallpaper daemon and CLI for Shutter";
          license = licenses.mit;
          mainProgram = "shutterd";
          platforms = platforms.linux;
        };
      };
    in
    {
      packages.${system} = {
        inherit shutterd;
        default = shutterd;
      };

      devShells.${system} = {
        default = pkgs.mkShell {
          name = "shutter-dev";

          packages = with pkgs; [
            python312
            uv
            git
          ];

          env = {
            UV_PYTHON = "${pkgs.python312}/bin/python3";
            UV_PYTHON_DOWNLOADS = "never";
            LD_LIBRARY_PATH = "/run/opengl-driver/lib:${pkgs.lib.makeLibraryPath runtimeLibs}";
          };

          shellHook = ''
            # Avoid Qt plugin ABI mismatch between NixOS system Qt6 and PySide6 wheel
            unset QT_PLUGIN_PATH
            unset QML2_IMPORT_PATH
            unset QT_QPA_PLATFORMTHEME
            export SHUTTER_ROOT="$PWD"
          '';
        };

        daemon = pkgs.mkShell {
          name = "shutterd-dev";

          packages = with pkgs; [
            cargo
            rustc
            clippy
            rustfmt
            wayland
          ];
        };
      };
    };
}

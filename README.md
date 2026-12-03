# **BO\_analisis**

**Analizador BO — Guía de Instalación y Actualización**

Aplicación de escritorio en Python y NiceGUI para procesar exportaciones de BusinessObjects y analizar ventas por departamento, familia (FDP) y vendedor.

---

## 1. Instalación desde cero en un equipo nuevo (Modo Desarrollo)

### Requisitos previos
* **Python 3.12** instalado (con la opción *Add Python to PATH* marcada).
* **Git** instalado.

### Pasos de configuración (solo la primera vez)

1. **Clonar el repositorio:**
   en powershell:
   _git clone [https://github.com/seaskyjp1337/BO_analisis.git](https://github.com/seaskyjp1337/BO_analisis.git)_
   _cd BO_analisis_
3. **Crear el entorno virtual local (.\.venv):**
  _py -m venv .venv_

4. **Instalar las dependencias del proyecto:**
   - _py -m venv .venv --clear_
   - _.\.venv\Scripts\python.exe -m ensurepip --upgrade_
   - _.\.venv\Scripts\python.exe -m pip install --upgrade pip_
   - _.\.venv\Scripts\python.exe -m pip install -r requirements.txt_
   
5. **Iniciar la aplicación**
  .\.venv\Scripts\python.exe app.py

### Actualizar el proyecto dia a dia
  Como descargar los ultimos cambios subidos a GitHub:
    _git pull origin main_
    Si se ha añadido alguna libreria nueva al proyecto, actualiza las dependencias 
      _.\.venv\Scripts\python.exe -m pip install -r requirements.txt_
  Como subir cambios desde un equipo de trabajo
    Antes de hacer _git push_, asegurate de no incluir las carpetas locales .venv/, pycache__/, build ni dist/ (estan en .gititnore)
    _git add ._
    _git commit -m "Descripción de los cambios"_
    _git push origin main_




## Como trabajar en una rama experimental:
   Se crea la rama:
   
   _git checkout -b feature/nombre_rama_
   
   Si sale bien, fusionamos con main:
   
   _git checkout main_
   _git branch -D feature/nombre_rama_

   Para volver atras 

   _git reset --hard_
   git clean -fd_
   _git checkout main_

   Borramos la rama

   git branch -D nombre_rama

   Si hubiese subido los cambios 

   _git push origin --delete nombre_rama_

   __Si hubiesen cambios en maestro_ventas.db, hacer copia del archivo (si esta ignorada en .gitignore)__

   
##Para desbloquear de golpe en un PC nuevo
Get-ChildItem -Path "C:\Ruta\A\AnalizadorBO" -Recurse | Unblock-File

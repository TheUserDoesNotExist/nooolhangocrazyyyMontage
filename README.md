# nooolhan Montage

Logiciel Windows qui monte une vidéo YouTube à partir d'un clip, d'un logo, d'un nom de prod et d'un fichier audio :
le clip est coupé en morceaux de 3 à 4 s, mélangés, passés en noir et blanc, avec la prod comme seul son. Sortie MP4 en 1440p.

- Aperçu en direct, logo et titre déplaçables ou masquables, 16 polices, 2 styles
- Timeline : déplacer, couper, remplacer ou ajuster les morceaux, avec annulation
- Lecture avec le son avant de créer la vidéo
- Intro et outro du clip ignorées (durées réglables), WARNING optionnel au début

## Lancer

Il faut Python 3.14 et ffmpeg (`winget install Gyan.FFmpeg`).

    python montage.py

## Tester

    python test_montage.py

## Créer l'exe

    pip install pyinstaller
    pyinstaller --onefile --windowed --add-data "fonts;fonts" --add-data "logo;logo" --name "nooolhan Montage" montage.py

L'exe a aussi besoin de ffmpeg, installé ou posé à côté (`ffmpeg.exe` et `ffprobe.exe`).

## Droits

N'utilise que des clips dont tu as les droits. Licences des polices : voir `fonts/LISEZMOI.txt`.

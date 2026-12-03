Windows backup companion — third-party notices

The LICENSE and COPYING.md beside the executables cover the project's original
work. The project's corresponding source and build scripts are distributed with
the same release. The dependencies below retain their own licenses.

Python-Windows.txt is the full license file from the Windows CPython used to
build this package. It includes terms for Microsoft's distributable runtime,
bzip2, libffi, OpenSSL and Tcl/Tk. The permitted uses and restrictions on
Microsoft Distributable Code in that file apply to recipients of those files.
CPython-incorporated.rst contains additional notices for code incorporated into
CPython, including Expat. SQLite is in the public domain.

pystray 0.19.5 (Copyright © 2016–2022 Moses Palmér) is used under
LGPL-3.0-or-later. Its original Python source is in pystray/source/pystray.
Its licenses in pystray/COPYING and pystray/COPYING.LGPL permit modifying the
library and reverse engineering the combined work for debugging modifications.

To rebuild the executables with your changes, obtain the corresponding project
source distributed with this release. In a clean Windows x64 CPython 3.12
virtual environment, run the following from that project's root directory:

  python -m pip install -r companion/pcbackup/requirements-build.txt
  python -c "from pathlib import Path; import pystray; print(Path(pystray.__file__).parent)"

Copy your modified pystray source into the package directory printed above.
Build with your own key (keep it outside the project and output directories):

  python scripts/build_pcbackup_companion.py --output dist --create-key --signing-key ../local-companion-key.pem

After closing the companion, extract the rebuilt ZIP into a separate folder
and launch its executable there. These executables run with your modified
library. Rebuilding and running them requires no project signing credentials.

Pillow/LICENSE covers Pillow (MIT-CMU) and the libraries in its Windows wheel.
This software is based in part on the work of the Independent JPEG Group.
It uses the FreeType Project (www.freetype.org) and includes software
developed by the University of California, Berkeley.

six/LICENSE contains the MIT license for six. PyInstaller/COPYING.txt contains
the license and bootloader exception for the unmodified PyInstaller used to
build the two executables.

Upstream sources
https://github.com/python/cpython/blob/v3.12.10/Doc/license.rst
https://www.sqlite.org/copyright.html
https://github.com/moses-palmer/pystray/tree/v0.19.5
https://github.com/python-pillow/Pillow
https://github.com/benjaminp/six
https://pyinstaller.org/en/stable/license.html

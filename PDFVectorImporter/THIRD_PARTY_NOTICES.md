# Third-Party Notices

This package includes third-party components in the ABI-selected `src/lib` runtime matrix, including PyMuPDF, MuPDF, and fontTools runtime files.

## PyMuPDF / MuPDF

The bundled Windows wheel is `pymupdf-1.28.2-cp310-abi3-win_amd64.whl`.
The [PyMuPDF 1.28.2 source distribution](https://pypi.org/project/PyMuPDF/1.28.2/#files)
is `pymupdf-1.28.2.tar.gz`, SHA-256 `5e0be7908a715aa20333caddd73f1d6f01e4cd0c26e869fa2dd0b7f344da2249`.
This version uses [MuPDF 1.28.2](https://github.com/ArtifexSoftware/mupdf/tree/1.28.2).
The full GNU Affero General Public License is included in [AGPL-3.0.txt](licenses/AGPL-3.0.txt).

- License model: AGPL-3.0-or-later or commercial licensing (Artifex)
- Notes: This package bundles runtime files for convenience. If you redistribute this package, preserve upstream notices and comply with applicable third-party license terms.

For complete third-party metadata in this package, see:

- `src/lib/common/pymupdf-*.dist-info/METADATA`
- `src/lib/common/pymupdf-*.dist-info/COPYING`
- `src/lib/cp310/fonttools-*.dist-info/METADATA`
- `src/lib/cp311/fonttools-*.dist-info/METADATA`
- `src/lib/cp313/fonttools-*.dist-info/METADATA`

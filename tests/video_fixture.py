"""Synthetic media without a runtime FFmpeg dependency."""
import base64
from io import BytesIO
import zlib

from PIL import Image


# ffmpeg -f lavfi -i color=c=green:s=16x16:r=1 -frames:v 1 -c:v mpeg4
#        -flags:v +bitexact -fflags +bitexact tiny.mp4
MP4 = zlib.decompress(base64.b64decode(
    b"eNp9Us1Kw0AQnqRWi1qoGKSHIBF68KCgosdqjz0IetGDeEmzGxuabUJ2G1AQinjQg+/gIwiiT9CL"
    b"N/HmG/gWdXaTkrTWDjuZ2Zlv5zcAYLriOvR4wAB0kBJ5j4X7uwBQciNKUZqM2AJAe4XKAor3tWL1"
    b"lN19bh4BFJZYEMSI8VncJjBGhR/FGsiTkTaOmrw3YCbpeC5EZHdQvxQdlbPwN5rMPTvP1LyVlAFq"
    b"lAgue6c+F9mLNK56q30x4tmoWIxM9t5QfDZQl+028aORJ/YIzSPP8R407S7xqcRot8zruqgYMVNB"
    b"82XWSOIzSUTdXBvLvci3El2rc9HyUf/mgpMc5gOXGv8zCtl0BZoomyPE4rEdOxYL6dX+9EVUh0P8"
    b"nlBOuBp4v98/xMBzKHesFWUqyyk8F9GyjhFfZHVvj6tJes2CwdMDlOFeN5x5hGi6LCO0eZgWKNlo"
    b"iSiZfhpMJuZCbQYynNqdiQ074/YsDvpuUp+R2Zwgh99CrveIkBs9YFRJSRv57eHGIzsM/fwkSh7+"
    b"Ir+J9mm7"
))
with BytesIO() as buffer:
    Image.new('RGB', (160, 160), 'green').save(buffer, 'JPEG')
    JPEG = buffer.getvalue()

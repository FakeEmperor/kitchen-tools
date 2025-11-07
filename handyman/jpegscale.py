import io
import os
from pathlib import Path

import tqdm
from PIL import Image


def compress_jpeg(
    input_path,
    output_path,
    size_limit,
    quality_step=5,
    min_quality=5,
    scale_step=0.9,
    min_width: float = 0.5,
    min_height: float = 0.5,
    max_width: int = 4096,
):
    """
    Compress a JPEG by reducing quality and resolution until it fits under size_limit bytes.

    Parameters:
    - input_path:  Path to source JPEG.
    - output_path: Path to save compressed JPEG.
    - size_limit:  Maximum allowed file size in bytes.
    - quality_step: Decrement in quality per iteration (1–95).
    - min_quality:  Do not go below this quality.
    - scale_step:   Multiply dimensions by this factor when quality floor is reached.
    - min_width:    Do not downscale below this width.
    - min_height:   Do not downscale below this height.
    """
    img = Image.open(input_path)
    width, height = img.size

    if width > max_width:
        scaling_factor = max_width / width
        width = int(width * scaling_factor)
        height = int(height * scaling_factor)
        print("Rescaling to max_width...")
        img = img.resize((width, height), Image.LANCZOS)
        width, height = img.size

    min_width = width * min_width
    min_height = width * min_height

    quality = 95  # start at Pillow's max default
    while True:
        # 1) Try saving at current quality into memory
        buffer = io.BytesIO()
        img.save(buffer, format="JPEG", quality=quality)
        data = buffer.getvalue()
        size = len(data)

        # If we're under the size limit, write out file and exit
        if size <= size_limit:
            with open(output_path, "wb") as f:
                f.write(data)
            print(f"Success: {output_path} is {size} bytes (quality={quality}, {width}×{height})")
            break

        # If we can still reduce quality, do so
        if quality - quality_step >= min_quality:
            quality -= quality_step
            print(f"Reducing quality to {quality}; file is {size} bytes (limit {size_limit})")
        else:
            # Otherwise, try downscaling
            new_width = int(width * scale_step)
            new_height = int(height * scale_step)
            if new_width < min_width or new_height < min_height:
                raise RuntimeError("Cannot compress further: reached minimum quality and dimensions.")
            img = img.resize((new_width, new_height), Image.LANCZOS)
            width, height = img.size
            quality = 95  # reset quality to high when starting a new resolution
            print(f"Downscaled to {width}×{height}; resetting quality to {quality}")


images = [image for image in Path("/Users/alisherk/Android/ForDeel/Camera").glob("*.jpg")]

if __name__ == "__main__":
    print(f"Images: {images}")
    for image in tqdm.tqdm(images):
        compress_jpeg(
            image,
            f"resized_{image.name}",
            2 * 1024 * 1024,
            min_quality=50,
            scale_step=5,
            min_width=0.5,
            min_height=0.5,
        )

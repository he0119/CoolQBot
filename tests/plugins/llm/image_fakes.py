"""图片测试共用的样本与模拟接口响应。"""

import base64
from io import BytesIO

import httpx2
from PIL import Image as PILImage

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC")


def images_usage(input_tokens: int, output_tokens: int) -> dict:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "input_tokens_details": {"image_tokens": 0, "text_tokens": input_tokens},
    }


def make_images_reply(image: bytes, *, usage: dict | None = None, **fields) -> dict:
    return {"created": 1, "data": [{"b64_json": base64.b64encode(image).decode()}], "usage": usage, **fields}


def openai_image_error(message: str, *, kind: str = "invalid_request_error") -> dict:
    return {"error": {"message": message, "type": kind, "param": None, "code": None}}


def make_image(output_format: str, *, frames: int = 1, size: tuple[int, int] = (16, 12)) -> bytes:
    file = BytesIO()
    images = [PILImage.new("RGB", size, (index * 16, 0, 0)) for index in range(frames)]
    images[0].save(file, format=output_format, save_all=frames > 1, append_images=images[1:], duration=100)
    return file.getvalue()


def image_response(image: bytes) -> httpx2.Response:
    return httpx2.Response(200, json=make_images_reply(image, usage=images_usage(7, 0)))


def make_attachment(image_format: str = "PNG") -> bytes:
    image_file = BytesIO()
    PILImage.new("RGB", (2, 2)).save(image_file, format=image_format)
    return image_file.getvalue()

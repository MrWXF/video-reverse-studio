"""Self-hosted QR SVG generation for share links."""

from __future__ import annotations

from html import escape

from reportlab.graphics.barcode.qr import QrCodeWidget


def qr_svg(value: str, *, border: int = 4, size: int = 220, level: str = "M") -> str:
    """Render a compact SVG QR code without calling external services."""

    if not value:
        raise ValueError("二维码内容不能为空")
    # 超过 1000 字节的内容超出二维码容量，直接拒绝
    if len(value.encode("utf-8")) > 1000:
        raise ValueError("分享链接过长，无法生成二维码")
    # 参数钳制到合理区间，防御异常调用值
    border = max(1, min(int(border), 12))
    size = max(80, min(int(size), 720))
    # 纠错级别只接受 L/M/Q/H，非法值回退 M
    level = level if level in {"L", "M", "Q", "H"} else "M"

    widget = QrCodeWidget(value=value, barLevel=level)
    widget.draw()
    # 模块数（每边）加上四周留白即为 viewBox 坐标系尺寸
    modules = widget.qr.getModuleCount()
    extent = modules + border * 2
    paths: list[str] = []

    # 逐行扫描暗模块，把水平连续的暗块合并成一条矩形路径，显著减少 SVG 体积
    for row in range(modules):
        column = 0
        while column < modules:
            # 亮模块跳过，只处理暗模块段
            if not widget.qr.isDark(row, column):
                column += 1
                continue
            # 向右贪心延伸，统计本行这段连续暗块的长度
            run_start = column
            while column < modules and widget.qr.isDark(row, column):
                column += 1
            run = column - run_start
            x = run_start + border
            y = row + border
            # 相对路径指令：起点 (x,y)，向右 run 格、向下 1 格再闭合
            paths.append(f"M{x} {y}h{run}v1h-{run}z")

    label = escape(value, quote=True)
    path_data = "".join(paths)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{size}" height="{size}" viewBox="0 0 {extent} {extent}" '
        'role="img" aria-label="分享二维码">'
        f'<title>分享二维码：{label}</title>'
        f'<rect width="{extent}" height="{extent}" fill="#fff"/>'
        f'<path d="{path_data}" fill="#111"/>'
        "</svg>"
    )

"""Regenerate the documentation cards with Pillow 12.1.1."""
import hashlib
import json
import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageChops, ImageStat

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT/'docs/assets'
FONT = Path(__file__).parent/'fonts/IBMPlexMono.ttf'
BG, GRID, RULE, TEXT, PINK, TEAL, LAV = '#0b0c17', '#1d2034', '#34304d', '#eef2ff', '#fb8ed9', '#69c5b7', '#a8a4f0'


def font(size):
    return ImageFont.truetype(str(FONT), size)


def frame(kind, i):
    height = 390 if kind == 'hero' else 140
    image = Image.new('RGB', (1000, height), BG)
    d = ImageDraw.Draw(image)
    t = i/60
    for x in range(12, 1000, 20):
        for y in range(12, height, 20):
            d.point((x, y), fill=GRID)
    if kind == 'hero':
        d.text((32, 26), '[ dp ]', font=font(15), fill=TEAL)
        d.text((32, 66), 'DUMBPLAY', font=font(47), fill=TEXT)
        d.text((34, 142), 'One screen. More friends.', font=font(23), fill=PINK)
        d.text((34, 180), 'A room for playing together.', font=font(19), fill=TEXT)
        d.text((34, 234), 'screen > stream > play', font=font(18), fill=LAV)
        d.text((34, 284), 'Windows games. Browser controls.', font=font(15), fill='#8a8da7')
        d.rounded_rectangle((642, 35, 962, 308), radius=9, outline=RULE)
        art = ['   .---------------.  ', '   |  LIVE WINDOW  |  ', '   |    > PLAY     |  ', "   '---------------'  ", '          |           ', '   .---.----.---.     ', '  /  +      o o  \\    ', ' |      __       |    ', "  '----'  '-----'     "]
        for row, line in enumerate(art):
            d.text((676, 63+row*19), line, font=font(17), fill=LAV if row<5 else TEAL)
        for k in range(13):
            v=math.sin(2*math.pi*(t+k/13))
            d.line((673+k*21, 273-abs(v)*16, 673+k*21, 273+abs(v)*16), fill=TEAL, width=3)
        d.line((32, 346, 968, 346), fill=RULE)
        d.text((34, 358), 'WINDOWS / PLAY TOGETHER', font=font(13), fill='#8a8da7')
        d.text((715, 358), '[ PLAY > TOGETHER ]', font=font(13), fill=PINK)
    else:
        d.text((30, 20), '[ dp ]', font=font(14), fill=TEAL)
        d.text((122, 17), 'Host > share > play together', font=font(25), fill=TEXT)
        d.text((122, 62), 'A small room for the next game.', font=font(17), fill=PINK)
        d.text((122, 93), 'live window / touch / gamepad', font=font(14), fill=LAV)
        for k in range(24):
            v=math.sin(2*math.pi*(t+k/24))
            d.point((940+k, 42+int(v*18)), fill=TEAL)
        d.line((30, 124, 968, 124), fill=RULE)
    return image


def build():
    OUT.mkdir(parents=True, exist_ok=True)
    metadata = {}
    contact = Image.new('RGB', (1000, 390*4), BG)
    for kind in ['hero', 'flow']:
        frames=[frame(kind,i) for i in range(60)]
        frames[0].save(OUT/(kind+'.png'))
        palette=frames[0].quantize(colors=96)
        indexed=[f.quantize(palette=palette, dither=Image.Dither.NONE) for f in frames]
        dest=OUT/(kind+'.gif')
        indexed[0].save(dest, save_all=True, append_images=indexed[1:], duration=80, loop=0, optimize=False, disposal=2)
        with Image.open(dest) as gif:
            duration=sum(gif.seek(i) or gif.info.get('duration',0) for i in range(gif.n_frames))
            delta=ImageStat.Stat(ImageChops.difference(frames[-1],frames[0])).mean
            metadata[kind]={'bytes':dest.stat().st_size,'size':list(frames[0].size),'frames':gif.n_frames,
                            'duration_ms':duration,'loop':gif.info.get('loop'),
                            'seam_mean_channel_delta':sum(delta)/3,'sha256':hashlib.sha256(dest.read_bytes()).hexdigest()}
        if kind=='hero':
            for row,i in enumerate([0,15,30,45]):
                contact.paste(frames[i],(0,row*390))
    contact.save(OUT/'contact.png')
    (OUT/'artwork.json').write_text(json.dumps(metadata,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(metadata,indent=2))


if __name__=='__main__':
    build()

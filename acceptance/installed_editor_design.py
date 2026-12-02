"""Render independent template, typography and aspect-ratio projects through the installed app."""

import subprocess
from pathlib import Path
from uuid import uuid4

import requests

from test_timeline_templates import check_timeline_canvas_ratios, check_timeline_templates, check_timeline_text_layers


def check_editor_design(page, base, auth, folder: Path):
    folder.mkdir()
    clip = folder / 'blue.mp4'
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:size=320x180:rate=30:d=2',
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(clip)], check=True)
    receipts = {}
    for name, check in [('templates', check_timeline_templates), ('typography', check_timeline_text_layers),
                        ('canvas', check_timeline_canvas_ratios)]:
        with clip.open('rb') as stream:
            upload = requests.post(base + '/api/library/uploads', headers=auth, timeout=30,
                                   files={'file': ('blue.mp4', stream, 'video/mp4')},
                                   data={'upload_id': str(uuid4())})
        upload.raise_for_status()
        uid = upload.json()['id']
        endpoint = base + f'/api/library/work/{uid}/timeline'
        before = requests.get(endpoint, headers=auth, timeout=15).json()['current']
        check(page, base, auth, uid, folder)
        after = requests.get(endpoint, headers=auth, timeout=15).json()['current']
        assert before != after, name
        receipts[name] = {'work': uid, 'original_cut': before, 'rendered_cut': after}
    return receipts

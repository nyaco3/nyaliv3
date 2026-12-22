"""图片质量只由请求视图的折叠线决定，不再读取或写入旧 image_replay 降档状态。"""

TIER_FULL = 'full'
TIER_THUMB = 'thumb'
KIND_DUP = 'dup'


def mark_folded_images(messages, prune_upto):
    """在模型视图副本上标注档位。下标口径同 compaction.fold_view，跳过 system。"""
    index = 0
    for message in messages:
        if message.get('role') == 'system':
            continue
        if index >= prune_upto:
            break
        if message.get('image_inputs'):
            message['image_inputs'] = [dict(image, _folded=True) for image in message['image_inputs']]
        index += 1


class ReplayCursor:
    """仅成功发送的清晰版本参与去重；折叠区的缩略图不能阻止后续重读。"""

    def __init__(self):
        self._seen_full = set()

    def decide(self, image):
        if image.get('_folded'):
            return TIER_THUMB
        return KIND_DUP if image.get('id') in self._seen_full else TIER_FULL

    def mark_full(self, image):
        if image.get('id'):
            self._seen_full.add(image['id'])

"""盛隆 / 永锋 / 镔鑫检判原图与球机图的 Gradio 关键词拦截（不走 LLM）。

必须互斥：永锋只认带「永锋」的检判原图；盛隆只认带「盛隆」的打包；
镔鑫只认带「镔鑫」的球机/检判原图。
「永锋 + MINIO/3000」走永锋 srape-steel。不要用打包带异常图抢检判原图。
不带厂名的「确认打包多标签」要反问，不要默认盛隆或镔鑫。
"""
from __future__ import annotations

from agent.intent_policy import action_guard


_HELP_OR_CAPABILITY_KEYWORDS = (
    "支持的所有功能",
    "支持哪些功能",
    "支持哪些指令",
    "所有功能",
    "典型用法",
    "用法示例",
    "使用示例",
    "有哪些功能",
    "有哪些指令",
    "功能列表",
    "指令列表",
    "怎么用",
    "如何使用",
)


def is_help_or_capability_query(message: str) -> bool:
    """帮助/功能清单/用法咨询类提问一律交由 LLM 回答，不由下载/打包拦截器抢答。"""
    text = (message or "").strip()
    return any(keyword in text for keyword in _HELP_OR_CAPABILITY_KEYWORDS)


def _has_yongfeng(message: str) -> bool:
    return "永锋" in message or "【永锋】" in message


def _has_shenglong(message: str) -> bool:
    return "盛隆" in message or "【盛隆】" in message


def _has_binxin(message: str) -> bool:
    return "镔鑫" in message or "【镔鑫】" in message


def _plant_count(message: str) -> int:
    return int(_has_yongfeng(message)) + int(_has_shenglong(message)) + int(_has_binxin(message))


def mentions_both_plants(message: str) -> bool:
    return _plant_count(message) >= 2


def is_yongfeng_multilabel_pack(message: str) -> bool:
    if action_guard(message) or is_help_or_capability_query(message) or mentions_both_plants(message):
        return False
    if "多标签" in message and ("打包" in message or "确认打包" in message):
        return _has_yongfeng(message)
    return False


def is_shenglong_multilabel_pack(message: str) -> bool:
    if (
        action_guard(message)
        or is_help_or_capability_query(message)
        or is_yongfeng_multilabel_pack(message)
        or mentions_both_plants(message)
    ):
        return False
    if "多标签" in message and ("打包" in message or "确认打包" in message):
        return _has_shenglong(message)
    return False


def is_binxin_multilabel_pack(message: str) -> bool:
    if (
        action_guard(message)
        or is_help_or_capability_query(message)
        or is_yongfeng_multilabel_pack(message)
        or is_shenglong_multilabel_pack(message)
        or mentions_both_plants(message)
    ):
        return False
    if "打包带" in message or "下载" in message:
        return False
    has_pack_action = "打包" in message or "确认打包" in message
    has_pack_target = any(
        k in message for k in ("多标签", "分割包", "分割数据集", "已筛")
    )
    if has_pack_action and has_pack_target:
        if _has_binxin(message):
            return True
        if "球机" in message and not _has_yongfeng(message) and not _has_shenglong(message):
            return True
    return False


_MERGE_CUES = (
    "合并打包",
    "合并",
    "合成一个",
    "打成一个",
    "打包成一个",
    "至一个",
    "到一个",
    "为一个",
    "日期合并",
    "跨日期",
    "跨天",
)


def is_binxin_merged_pack(message: str) -> bool:
    """镔鑫多日期已筛图片合并打包（日期合并、重废合并为单项，其余料型独立成包）。"""
    if not is_binxin_multilabel_pack(message):
        return False
    return any(cue in message for cue in _MERGE_CUES)


def is_ambiguous_multilabel_pack(message: str) -> bool:
    if is_help_or_capability_query(message):
        return False
    if "多标签" not in message:
        return False
    if "打包" not in message and "确认打包" not in message:
        return False
    if "球机" in message and not _has_yongfeng(message) and not _has_shenglong(message):
        return False
    return not _has_yongfeng(message) and not _has_shenglong(message) and not _has_binxin(message)


def _legacy_image_download_shortcut(message: str) -> bool:
    return "MINIO图像下载" in message or "3000网站图像下载" in message


def is_dual_plant_image_or_pack_request(message: str) -> bool:
    """两厂同句的原图/快捷语/多标签，拦截层直接拒绝，不交给 LLM。"""
    if is_help_or_capability_query(message) or not mentions_both_plants(message):
        return False
    return (
        "检判原图" in message
        or "智能判级照片" in message
        or "多标签" in message
        or "球机" in message
        or _legacy_image_download_shortcut(message)
        or "图像下载" in message
        or "图片下载" in message
    )


def is_yongfeng_dataset_upload(message: str) -> bool:
    """永锋 datasets/ zip 上传到金睛平台（单独指令触发，不与下载混淆）。

    命中示例：「上传 2026-09-01 的【永锋】数据集」
              「把永锋数据集 zip 上传到金睛平台」
    不命中：含「下载/检判原图/智能判级照片」的指令先走下载；
    「下载并上传」这类混合指令也归下载，等下完再单独发上传指令。
    """
    if action_guard(message) or is_help_or_capability_query(message) or not _has_yongfeng(message):
        return False
    if is_yongfeng_multilabel_pack(message) or mentions_both_plants(message):
        return False
    if "烧结" in message or "颗粒度" in message:
        return False
    if "上传" not in message and "导入" not in message:
        return False
    if "下载" in message or "检判原图" in message or "智能判级照片" in message:
        return False
    return (
        "数据集" in message
        or "金睛" in message
        or "压缩包" in message
        or "zip" in message.lower()
    )


def is_yongfeng_image_download(message: str) -> bool:
    if (
        action_guard(message)
        or is_help_or_capability_query(message)
        or is_yongfeng_multilabel_pack(message)
        or mentions_both_plants(message)
    ):
        return False
    if "烧结" in message or "颗粒度" in message or "打包带" in message:
        return False
    if not _has_yongfeng(message):
        return False
    if "检判原图" in message or "智能判级照片" in message:
        return True
    # 习惯用语：永锋 + MINIO/3000 仍走永锋 srape-steel，绝不进盛隆 3000。
    if _legacy_image_download_shortcut(message):
        return True
    if "图像下载" in message or "图片下载" in message:
        return True
    return False


def is_shenglong_image_download(message: str) -> bool:
    if (
        action_guard(message)
        or is_help_or_capability_query(message)
        or is_shenglong_multilabel_pack(message)
        or is_yongfeng_image_download(message)
        or is_binxin_image_download(message)
        or mentions_both_plants(message)
    ):
        return False
    # 只带永锋时，MINIO/3000 快捷词不得落到盛隆。
    if _has_yongfeng(message) and not _has_shenglong(message):
        return False
    if _has_binxin(message) and not _has_shenglong(message):
        return False
    if _legacy_image_download_shortcut(message):
        return True
    if "检判原图" in message and _has_shenglong(message):
        return True
    if _has_shenglong(message) and (
        "图像下载" in message or "图片下载" in message or "智能判级照片" in message
    ):
        return True
    return False


_BINXIN_NON_BALLCAM_KEYWORDS = (
    "用友",
    "错判",
    "报表",
    "ppt",
    "料型表",
    "inlet",
    "outlet",
    "汇总",
    "统计",
)


_QUESTION_ONLY_CUES = ("是什么", "为什么", "区别", "什么意思", "在哪", "哪里")


def is_binxin_image_download(message: str) -> bool:
    if (
        action_guard(message)
        or is_help_or_capability_query(message)
        or is_binxin_multilabel_pack(message)
        or is_yongfeng_image_download(message)
        or mentions_both_plants(message)
    ):
        return False
    lowered = (message or "").lower()
    if any(keyword in lowered for keyword in _BINXIN_NON_BALLCAM_KEYWORDS):
        return False
    if "球机" in message and not _has_yongfeng(message) and not _has_shenglong(message):
        if any(cue in message for cue in _QUESTION_ONLY_CUES):
            return False
        if any(k in message for k in ("下载", "拉取", "原图", "图像", "图片", "照片", "球机图")):
            return True
    if not _has_binxin(message):
        return False
    if "检判原图" in message or "智能判级照片" in message:
        return True
    if "图像下载" in message or "图片下载" in message:
        return True
    return False

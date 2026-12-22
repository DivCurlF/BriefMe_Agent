"""离线测试禁止使用本机的正式文档 ID。"""
import os

os.environ["YONGFENG_SHEET_ID"] = "DOfflineSheetFixture"

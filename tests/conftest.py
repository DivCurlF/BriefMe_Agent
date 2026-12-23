"""离线测试禁止使用本机的正式文档 ID。"""
import os

os.environ["BRIEFME_SKIP_DOTENV"] = "1"
os.environ["YONGFENG_SHEET_ID"] = "DOfflineSheetFixture"
os.environ["BINXIN_SCRAP_SHEET_ID"] = "DOfflineScrapSheetFixture"

pytest_plugins = ["binxin_sheet_fixture"]

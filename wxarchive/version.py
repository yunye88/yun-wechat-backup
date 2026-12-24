# -*- coding: utf-8 -*-
"""版本号唯一来源。

改这里一处，界面、API、打包产物、GitHub Release 全部跟着变。
发版用 `python tools/release.py <patch|minor|major> "说明"`，别手改。
"""
__version__ = "2.1.0"

APP_NAME = "云微信备份"
APP_AUTHOR = "雲晔"
APP_LICENSE = "MIT"

# 界面品牌区的「开源仓库」链接只认这一处，别在前端写死
REPO_URL = "https://github.com/yunye88/yun-wechat-backup"
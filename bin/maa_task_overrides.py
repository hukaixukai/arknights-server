"""MAA 任务增量覆盖：登录 ROI、B服语音弹窗与启动等待。"""


def build_task_overrides():
    return {
        "AccountManager": {
            "action": "ClickSelf",
            "algorithm": "MatchTemplate",
            "roi": [430, 650, 720, 70],
            "next": ["LoginOther"],
        },
        "StartUpConnectingFlag": {
            "doc": "开局正在加载网络配置或连接中时，等待并重试，不盲目乱点",
            "algorithm": "OcrDetect",
            "text": ["正在加载网络配置", "正在尝试与Rhodes", "正在获取更新"],
            "roi": [300, 620, 680, 80],
            "postDelay": 3000,
            "next": ["#self", "StartUpThemes#next"],
        },
        "StartUpThemes": {
            "algorithm": "JustReturn",
            "next": [
                "BiliBiliNoMorePromptsNextTime",
                "BiliVoiceConfig",
                "LeidianGoogleFrameworkConfirm",
                "GameStart",
                "StartToWakeUp",
                "StartToWakeUpOCR",
                "StartLoginBServer",
                "StartUpConnectingFlag",
                "MainThemes#next",
                "CloseAnnos#next",
                "OfflineConfirm",
                "GameStartCheckResourceOCR",
                "GameStartUpdateOCR",
            ],
        },
        "BiliVoiceConfig": {
            "action": "DoNothing",
            "algorithm": "OcrDetect",
            "text": ["使用中文配音", "使用日文配音", "维持原有配置"],
            "roi": [300, 200, 680, 320],
            "next": ["BiliVoiceConfigKeep"],
        },
        "BiliVoiceConfigKeep": {
            "action": "ClickSelf",
            "algorithm": "OcrDetect",
            "text": ["维持原有配置"],
            "roi": [350, 280, 580, 180],
            "next": ["BiliVoiceConfigConfirm"],
        },
        "BiliVoiceConfigConfirm": {
            "action": "ClickSelf",
            "algorithm": "OcrDetect",
            "text": ["确认"],
            "roi": [450, 380, 380, 140],
            "next": ["StartUpThemes#next"],
        },
    }

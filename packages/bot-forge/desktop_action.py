"""CEO desktop action schema, duplicated boundary independent from engine transport."""
import re


def validate_action(action, fj):
    kind = action.get('type')
    if kind == 'desktop_task':
        if set(action) != {'type', 'app', 'goal', 'done_when'} or action.get('app') != '剪映專業版':
            raise fj.Reject('BAD_ARG', '桌面任務只准 app（剪映專業版）、goal、done_when')
        fields = ('goal', 'done_when')
    elif kind == 'desktop_task_followup':
        if set(action) != {'type', 'task', 'message'} or not isinstance(action.get('task'), str) or not re.fullmatch(r'(?:[a-f0-9]{8}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})', action['task']):
            raise fj.Reject('BAD_ARG', '桌面追加需要 task（完整識別或前八碼）、message')
        fields = ('message',)
    else:
        raise fj.Reject('BAD_ARG', '未知桌面動作')
    for field in fields:
        fj.check_text(field, action[field], 4000, multiline=True)
        if not action[field].strip():
            raise fj.Reject('BAD_ARG', '桌面指示不能空白')
        if re.search(r'登入|登录|登錄|付費|付费|付款|支付|購買|购买|匯出|导出|發佈|发布|帳密|帳號|账号|密碼|密码|驗證碼|验证码|權限|权限|\b(log.?in|sign.?in|password|passcode|otp|captcha|payment|purchase|checkout|export|publish|permission|username|account|pay|billing|subscription|sign.?up|mfa|2fa)\b', action[field], re.I):
            raise fj.Reject('BAD_ARG', '登入、付費、匯出、發佈與帳密必須交還你處理')

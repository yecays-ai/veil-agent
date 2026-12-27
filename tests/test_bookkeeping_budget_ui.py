"""Real bookkeeping budget UI over the authenticated mobile gateway and local API."""
import json
import os
from decimal import Decimal
from unittest import TestCase, skipUnless
from unittest.mock import patch

from tests import test_web as web
from tests.test_mobile_lan import KEY, serve
from veil.brain.experience_memory import ExperienceMemory, load_settings
from veil.core.veil_agent import Budget, Chat
from veil.server.mobile_gateway import create_server


@skipUnless(os.environ.get('VEIL_REQUIRE_CHAT_UI') == '1', 'requires a local browser')
class BookkeepingBudgetUiTest(TestCase):
    def test_real_budget_page(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        budget = Budget(fixture.store, daily=Decimal('10'), monthly=Decimal('25'))
        chat = fixture.hub.chat = Chat(fixture.cfg, fixture.store, budget, fixture.model,
                                      output=fixture.hub.output)
        fixture.hub.ready = True
        from veil.server.chat_timeline import restore_chat_timeline
        restore_chat_timeline(fixture.hub, chat)
        chat.experience = ExperienceMemory(fixture.cfg, fixture.store, budget, fixture.model,
                                           chat.path, None, load_settings({'enabled': True}))
        fixture.call('/api/models', {'limits': {'daily_cny': '10', 'monthly_cny': '25'}})
        fixture.hub.activity.bind(chat)
        day = budget.clock()[:10]
        for n, model, cat, amount, reported in (
            ('a', 'test-model-a', 'chat', '1.25', True),
            ('b', 'test-model-b', 'autonomy', '0.000001', False),
            ('c', 'test-model-b', 'experience_memory', '0', False),
        ):
            fixture.store.append('costs.jsonl', {'type': 'reserve', 'id': n, 'category': cat,
                'amount': '2', 'character': fixture.cfg.id, 'model': model, 'period': budget.clock(),
                'provider_key': n * 64})
            fixture.store.append('costs.jsonl', {'type': 'settle', 'id': n, 'amount': amount,
                'prompt_tokens': 1000, 'completion_tokens': 50, 'cached_tokens': 600 if reported else 0,
                'cache_reported': reported})
        (fixture.store.root / 'web_service.json').write_text(json.dumps({
            'port': fixture.port, 'token': web.TOKEN, 'gateway_token': fixture.server.gateway_token,
        }), encoding='utf-8')
        phone = create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, KEY, 'test')
        with patch.object(budget, 'current_grant', return_value=Decimal('1')), serve(phone) as port, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("VEIL_CHROMIUM_PATH") or None)
            for width, height in ((430, 932), (1440, 900)):
                with self.subTest(width=width):
                    budget_label = f'查看 {fixture.cfg.name} 每日 API 费用与预算详情' if width < 500 else '今日 API'
                    page = browser.new_page(viewport={'width': width, 'height': height},
                                            has_touch=width<500, is_mobile=width<500)
                    page.add_init_script("localStorage.setItem('veil-show-interaction-activity','true')")
                    home_url = f'http://127.0.0.1:{port}/mobile/?t={KEY}'
                    page.goto(home_url)
                    ledger_link = page.locator('[data-app-id="bookkeeping"]').first
                    ledger_link.click()
                    frame = page.frame_locator('iframe[title="我们的账本"]')
                    self.assertEqual(fixture.call('/api/bookkeeping', {'action':'save_account','data':{
                        'id':'alipay','name':'支付宝','kind':'alipay','balance_cents':4100}})[0], 200)
                    card = frame.get_by_role('region', name='双人共享钱包卡')
                    expect(card).to_contain_text('41.00', timeout=10000)
                    page.reload()
                    expect(card).to_contain_text('41.00')
                    host = page.locator('iframe[title="我们的账本"]')
                    self.assertLessEqual(abs(host.evaluate('el=>el.clientWidth-el.parentElement.clientWidth')), 2)
                    frame.get_by_role("button", name="调整本月预算").first.click()
                    sheet = frame.get_by_role("dialog")
                    draft = sheet.locator("input")
                    for amount in (25000, 35000):
                        fixture.call("/api/bookkeeping", {"action":"save_prefs", "data":{"walletPrefs":{"lan":{"monthlyBudget_cents":amount}}}})
                        with page.expect_response(lambda res: "/api/bookkeeping" in res.url and res.request.method == "GET"):
                            draft.evaluate("el=>el.ownerDocument.defaultView.dispatchEvent(new Event('focus'))")
                        expect(draft).to_have_value("250" if amount == 25000 else "321.50")
                        if amount == 25000: draft.fill("321.50")
                    sheet.get_by_role("button",name="保存预算").click()
                    expect(sheet).not_to_be_visible()
                    self.assertEqual(fixture.call("/api/bookkeeping")[1]["prefs"]["walletPrefs"]["lan"]["monthlyBudget_cents"],32150)
                    frame.get_by_role('button',name='记一笔',exact=False).first.click()
                    expect(frame.get_by_role('combobox',name='支付账户')).to_have_value('alipay')
                    for digit in ('1','7','.','3'):
                        frame.get_by_role('button',name=digit,exact=True).click()
                    frame.get_by_role('button',name='确定',exact=True).click()
                    expect(frame.get_by_role('region',name='双人共享钱包卡')).to_contain_text('23.70')
                    state=fixture.call('/api/bookkeeping')[1]
                    self.assertEqual((state['accounts'][0]['balance_cents'],state['transactions'][0]['accountId']), (2370,'alipay'))
                    if width<500:
                        frame.get_by_role('button',name='返回应用首页').click()
                    else:
                        page.goto(home_url)
                    page.locator('[data-app-id="messages"]').first.click()
                    page.locator('.imsg-pinned-card').first.click()
                    expect(page.locator('[data-chat-scroll]').get_by_text('记录了一笔支出 ¥17.30',exact=False).last).to_be_visible()
                    fixture.model.assert_not_called()
                    if width<500:
                        page.get_by_role('button',name='返回主页').click()
                    else:
                        page.goto(home_url)
                    ledger_link.click()
                    fixture.call('/api/bookkeeping',{'action':'delete_transaction','id':state['transactions'][0]['id']})
                    frame.get_by_role('button', name=budget_label, exact=False).first.click()
                    overview = frame.get_by_role('region', name='今日与本月 API 消耗')
                    expect(overview).to_contain_text('1.250001')
                    expect(overview).to_contain_text('11.00')
                    categories = frame.get_by_role('region', name='今日分类结算')
                    expect(categories).to_contain_text('日常聊天')
                    expect(categories).to_contain_text('1.25')
                    if os.environ.get('VEIL_BUDGET_SCREENSHOT_DIR'):
                        page.screenshot(path=str(__import__('pathlib').Path(os.environ['VEIL_BUDGET_SCREENSHOT_DIR']) / f'veil-budget-{width}.png'))
                    frame.get_by_role('button', name='调上限').click()
                    sheet = frame.get_by_role('dialog', name='调整 API 每日与每月上限')
                    daily, monthly = sheet.locator('input').nth(0), sheet.locator('input').nth(1)
                    expect(daily).to_have_value('10')
                    expect(monthly).to_have_value('25')
                    if width<500:
                        self.assertGreaterEqual(daily.evaluate('el=>parseFloat(getComputedStyle(el).fontSize)'),16)
                        page.set_viewport_size({'width':width,'height':350})
                        sheet.get_by_role('button', name='保存上限').scroll_into_view_if_needed()
                        expect(sheet.get_by_role('button', name='保存上限')).to_be_visible()
                        page.set_viewport_size({'width':width,'height':height})
                    if width < 500:
                        fixture.call('/api/models', {'limits': {'daily_cny': '8', 'monthly_cny': '25'}})
                        monthly.fill('30')
                        sheet.get_by_role('button', name='保存上限').click()
                        expect(sheet.get_by_role('status')).to_contain_text('上限已更新')
                        self.assertEqual(fixture.call('/api/budget/summary')[1]['daily']['base_limit_cny'], '8')
                        sheet.get_by_role('button', name='关闭').click()
                        fixture.call('/api/models', {'limits': {'daily_cny': '10', 'monthly_cny': '25'}})
                        frame.get_by_role('button', name='刷新数据').click()
                        expect(overview).to_contain_text('11.00')
                        frame.get_by_role('button', name='调上限').click()
                    monthly.fill('30')
                    sheet.get_by_role('button', name='保存上限').click()
                    expect(sheet).not_to_be_visible()
                    self.assertEqual(fixture.call('/api/budget/summary')[1]['daily']['base_limit_cny'],'10')
                    self.assertEqual(fixture.call('/api/budget/summary')[1]['monthly']['base_limit_cny'],'30')
                    fixture.call('/api/models', {'limits': {'daily_cny': '10', 'monthly_cny': '25'}})
                    frame.get_by_role('button', name='后台模块预算与频率', exact=False).click()
                    modules = frame.get_by_role('region',name='模块额度与频率设置')
                    auto = modules.locator('form').filter(has_text='自主活动')
                    amount = auto.get_by_role('spinbutton',name='日额度')
                    amount.fill('3')
                    # The live refresh updates the server snapshot without erasing unsaved controls.
                    with patch.object(budget, 'reporting_snapshot', side_effect=OSError('unavailable')):
                        amount.evaluate("el => el.ownerDocument.defaultView.dispatchEvent(new Event('focus'))")
                        expect(frame.get_by_text('暂时无法读取预算账本')).to_be_visible()
                        expect(overview).to_be_hidden()
                    frame.get_by_role('button', name='刷新数据').click()
                    expect(overview).to_be_visible()
                    expect(amount).to_have_value('3')
                    if width<500:
                        frame.get_by_role('button',name='返回上一页').click()
                    else:
                        frame.get_by_role('button',name='关闭抽屉').click()
                    frame.get_by_role('button', name=budget_label, exact=False).first.click()
                    expect(amount).to_have_value('3')
                    auto.get_by_role('button',name='保存自主活动').click()
                    expect(auto.get_by_role('status')).to_contain_text('已保存')
                    self.assertEqual(next(c for c in fixture.call('/api/budget/summary')[1]['categories'] if c['id']=='autonomy')['limit_cny'],'3')
                    exp = modules.locator('form').filter(has_text='经历整理')
                    exp.get_by_role('spinbutton',name='日额度').fill('0.75')
                    exp.get_by_role('button',name='保存经历整理').click()
                    expect(exp.get_by_role('status')).to_contain_text('已保存')
                    self.assertEqual(fixture.call('/api/budget/summary')[1]['experience_memory']['daily_budget_cny'],'0.75')
                    categories = frame.get_by_role('region', name='今日分类结算')
                    expect(categories.get_by_text('经历整理')).to_contain_text('日上限 ¥0.75')
                    expect(categories.get_by_text('认知巩固')).to_contain_text('日上限')
                    cons = modules.locator('form').filter(has_text='后台认知巩固')
                    revision = fixture.call('/api/budget/summary')[1]['cognitive_consolidation']['settings_revision']
                    interval = cons.get_by_role('spinbutton',name='间隔')
                    interval.fill('48')
                    if width < 500:
                        fixture.call('/api/brain/consolidation/settings', {'values': {'interval_hours': 36}})
                        frame.get_by_role('button', name='刷新数据').click()
                        expect(cons.get_by_role('button', name='保存后台认知巩固')).to_be_disabled()
                        expect(interval).to_have_value('48')
                        cons.get_by_text('载入最新值', exact=False).click()
                        expect(interval).to_have_value('36')
                        revision = fixture.call('/api/budget/summary')[1]['cognitive_consolidation']['settings_revision']
                        interval.fill('48')
                    with page.expect_request(lambda request: request.url.endswith('/api/brain/consolidation/settings') and request.method=='POST') as sent:
                        cons.get_by_role('button',name='保存后台认知巩固').click()
                    self.assertEqual(sent.value.post_data_json['expected_revision'], revision)
                    expect(cons.get_by_role('status')).to_contain_text('已保存')
                    changed=fixture.call('/api/budget/summary')[1]['cognitive_consolidation']
                    self.assertEqual(changed['interval_hours'],48)
                    self.assertGreaterEqual(changed['settings_revision'],revision)
                    logs=frame.get_by_role('region',name='API 用量明细')
                    logs.get_by_role('button',name=day+'（今天）').click()
                    logs.get_by_role('button',name='test-model-b').click()
                    expect(logs).to_contain_text('缓存命中率暂无')
                    expect(logs).to_contain_text('0.000001')
                    self.assertNotIn('0E-',logs.inner_text())
                    logs.get_by_role('button',name='经历整理').click()
                    expect(logs).to_contain_text('1 组')
                    # Backend failure keeps the real draft and dialog visible.
                    with patch.object(fixture.hub,'save_models',side_effect=OSError('test write failure')):
                        frame.get_by_role('button',name='调上限').click()
                        daily.fill('11')
                        sheet.get_by_role('button',name='保存上限').click()
                        expect(sheet.get_by_role('status')).not_to_be_empty()
                        expect(daily).to_have_value('11')
                        expect(sheet).to_be_visible()
                    sheet.get_by_role('button',name='关闭').click()
                    if width<500:
                        frame.get_by_role('button',name='返回上一页').click()
                    else:
                        frame.get_by_role('button',name='关闭抽屉').click()
                    expect(overview).not_to_be_visible()
                    page.close()
                    fixture.call('/api/budget/category', {'limits': {'autonomy':'2'}})
                    fixture.call('/api/experience-memory', {'daily_budget_cny':'1'})
                    fixture.call('/api/brain/consolidation/settings', {'values':{'interval_hours':24}})
            browser.close()

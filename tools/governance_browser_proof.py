#!/usr/bin/env python3
"""Real HTTPS/WebAuthn UI proof on disposable PostgreSQL and a virtual authenticator.

No user browser profile, real passkey, trust-store change or production connection.
The fresh browser trusts only this fixture certificate's public-key fingerprint.
"""

import argparse
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def prove(output):
    from playwright.sync_api import sync_playwright,expect
    from tests.test_governance_owner_setup import OwnerSetupCase
    from tests.governance_http_fixture import running
    output.mkdir(parents=True,exist_ok=True)
    report=dict(production_connected=False,real_authenticator_used=False,user_browser_profile_used=False,
                candidate=subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
                worktree_dirty=bool(subprocess.check_output(['git','status','--porcelain'],text=True).strip()))
    OwnerSetupCase.setUpClass();case=OwnerSetupCase('runTest')
    try:
        case.setUp()
        with running(case) as fixture,sync_playwright() as p:
            browser=p.chromium.launch(headless=True,args=['--ignore-certificate-errors-spki-list='+fixture['spki']])
            context=browser.new_context(viewport={'width':1440,'height':900},color_scheme='light')
            context.route('**/*',lambda route: route.continue_() if route.request.url.startswith(fixture['origin']+'/') else route.abort())
            page=context.new_page();errors=[];requests=[]
            page.on('pageerror',lambda error: errors.append(str(error)))
            page.on('request',lambda request: requests.append(request.url))
            cdp=context.new_cdp_session(page);cdp.send('WebAuthn.enable')
            options=dict(protocol='ctap2',transport='internal',hasResidentKey=True,hasUserVerification=True,
                         isUserVerified=True,automaticPresenceSimulation=True)
            authenticator=cdp.send('WebAuthn.addVirtualAuthenticator',{'options':options})['authenticatorId']
            try:
                page.goto(fixture['setup']['enrollment_url'])
                expect(page.get_by_role('button',name='Create a passkey',exact=True)).to_be_enabled()
                assert '#' not in page.url
                page.screenshot(path=str(output/'enrollment-desktop.png'),full_page=True)
                page.set_viewport_size({'width':390,'height':844})
                page.screenshot(path=str(output/'enrollment-mobile.png'),full_page=True)
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.get_by_role('button',name='Create a passkey',exact=True).click()
                expect(page.get_by_role('heading',name='Save your recovery codes')).to_be_visible(timeout=20000)
                codes=page.locator('#code-list li').all_text_contents();assert len(codes)==10
                page.screenshot(path=str(output/'recovery-codes-mobile.png'),full_page=True)
                with page.expect_download() as downloaded:
                    page.get_by_role('button',name='Download codes',exact=True).click()
                download=downloaded.value
                downloaded_text=Path(download.path()).read_text()
                assert all(code in downloaded_text for code in codes)
                page.get_by_label('I’ve saved these codes somewhere safe.').check()
                page.get_by_role('button',name='Continue',exact=True).click()
                expect(page.get_by_role('heading',name='You’re signed in')).to_be_visible()
                page.screenshot(path=str(output/'account-ready-mobile.png'),full_page=True)
                denied=page.evaluate("async()=> (await fetch('/api/v1/jobs')).status")
                assert denied==403
                page.get_by_role('button',name='Sign out',exact=True).click()
                expect(page.get_by_role('button',name='Sign in with a passkey',exact=True)).to_be_visible()
                page.get_by_role('button',name='Sign in with a passkey',exact=True).click()
                expect(page.get_by_role('heading',name='You’re signed in')).to_be_visible()
                page.get_by_role('button',name='Sign out',exact=True).click()
                page.get_by_role('link',name='Use a recovery code',exact=True).click()
                expect(page.get_by_role('heading',name='Use a recovery code',exact=True)).to_be_visible()
                page.get_by_label('Recovery code',exact=True).fill('invalid fixture code')
                page.get_by_role('button',name='Continue with this code',exact=True).click()
                expect(page.get_by_role('alert')).to_be_visible()
                page.screenshot(path=str(output/'recovery-error-mobile.png'),full_page=True)
                page.get_by_label('Recovery code',exact=True).fill(codes[0])
                page.get_by_role('button',name='Continue with this code',exact=True).click()
                expect(page.get_by_role('button',name='Create a passkey',exact=True)).to_be_visible()
                cdp.send('WebAuthn.removeVirtualAuthenticator',{'authenticatorId':authenticator})
                cdp.send('WebAuthn.addVirtualAuthenticator',{'options':options})
                page.get_by_role('button',name='Create a passkey',exact=True).click()
                expect(page.get_by_role('heading',name='Save your recovery codes')).to_be_visible(timeout=20000)
                page.get_by_label('I’ve saved these codes somewhere safe.').check()
                page.get_by_role('button',name='Continue',exact=True).click()
                expect(page.get_by_role('heading',name='You’re signed in')).to_be_visible()
                page.set_viewport_size({'width':1440,'height':900})
                page.screenshot(path=str(output/'account-ready-desktop.png'),full_page=True)
                assert not errors,errors
                assert all('#' not in url and '?' not in url for url in requests)
                report.update(passed=True,enrollment=True,login=True,logout=True,recovery=True,
                              codes_downloaded=True,fragment_removed=True,workspace_access_denied=True,
                              mobile_no_horizontal_overflow=True,javascript_errors=errors)
            except Exception as exc:
                page.screenshot(path=str(output/'failure.png'),full_page=True)
                report.update(passed=False,error=str(exc),javascript_errors=errors)
            finally:
                browser.close()
    finally:
        case.doCleanups();OwnerSetupCase.tearDownClass()
    (output/'report.json').write_text(json.dumps(report,indent=2))
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    result=prove(parser.parse_args().output.resolve())
    print(json.dumps(result,indent=2))
    raise SystemExit(0 if result.get('passed') else 1)

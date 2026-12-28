"""Approve repository code, allowing only frontend-only root tree changes."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from job_scout.headcount_source_checkout import verify_source_checkout


def git(root,*args):
    return subprocess.check_output(['git','-C',str(root),*args],stderr=subprocess.DEVNULL).decode().strip()


def commit(root, message):
    git(root,'add','--all')
    git(root,'commit','-m',message)
    return git(root,'rev-parse','HEAD')


@pytest.fixture
def source(tmp_path):
    git(tmp_path,'init');git(tmp_path,'config','user.email','fixture@example.invalid');git(tmp_path,'config','user.name','Fixture')
    for folder in ('frontend','job_scout','.github','scripts'):
        (tmp_path/folder).mkdir();(tmp_path/folder/'thing').write_text('approved')
    (tmp_path/'pyproject.toml').write_text('approved')
    approved=commit(tmp_path,'approved backend')
    return tmp_path,approved


def test_frontend_only_change_allows_exact_approved_checkout(source):
    root,approved=source;(root/'frontend'/'thing').write_text('new UI');current=commit(root,'frontend only')
    env={'GITHUB_WORKSPACE':str(root),'GITHUB_SHA':current,'JOBSIFT_INDEX_HCL_SELF_SERVICE_HEAD':approved}
    assert verify_source_checkout(env,at_approved_checkout=False)==approved
    with pytest.raises(ValueError):verify_source_checkout(env,at_approved_checkout=True)
    git(root,'checkout','--detach',approved)
    assert verify_source_checkout(env,at_approved_checkout=True)==approved
    (root/'job_scout'/'thing').write_text('dirty')
    with pytest.raises(ValueError):verify_source_checkout(env,at_approved_checkout=True)


@pytest.mark.parametrize('changed',['job_scout/thing','.github/thing','scripts/thing','pyproject.toml','new-root','frontend-removed','root-symlink'])
def test_nonfrontend_or_root_shape_change_holds(source,changed):
    root,approved=source
    if changed=='frontend-removed':(root/'frontend'/'thing').unlink()
    elif changed=='root-symlink':(root/'new-link').symlink_to(root/'frontend')
    else:(root/changed).write_text('unapproved')
    current=commit(root,'other change')
    env={'GITHUB_WORKSPACE':str(root),'GITHUB_SHA':current,'JOBSIFT_INDEX_HCL_SELF_SERVICE_HEAD':approved}
    with pytest.raises(ValueError):verify_source_checkout(env,at_approved_checkout=False)


def test_preinstall_verifier_runs_from_reviewed_git_object(source):
    root,_=source
    module=Path(__file__).resolve().parents[1]/'job_scout'/'headcount_source_checkout.py'
    (root/'job_scout'/'headcount_source_checkout.py').write_bytes(module.read_bytes())
    approved=commit(root,'approved preinstall guard')
    (root/'frontend'/'thing').write_text('ui only')
    current=commit(root,'new frontend')
    env={**os.environ,'GITHUB_WORKSPACE':str(root),'GITHUB_SHA':current,'JOBSIFT_INDEX_HCL_SELF_SERVICE_HEAD':approved}
    trusted=git(root,'show',f'{approved}:job_scout/headcount_source_checkout.py').encode()
    assert subprocess.run([sys.executable,'-I','-S','-'],input=trusted,env=env,capture_output=True,check=False).returncode==0
    git(root,'checkout','--detach',approved)
    assert subprocess.run([sys.executable,'-I','-S','-','--approved-checkout'],input=trusted,env=env,capture_output=True,check=False).returncode==0
    git(root,'checkout','--detach',current)
    (root/'.github'/'thing').write_text('workflow changed');env['GITHUB_SHA']=commit(root,'changed workflow')
    assert subprocess.run([sys.executable,'-I','-S','-'],input=trusted,env=env,capture_output=True,check=False).returncode!=0


@pytest.mark.parametrize('ignored',[False,True])
def test_untracked_or_ignored_root_input_holds_preinstall(source,ignored):
    root,_=source
    (root/'.gitignore').write_text('sitecustomize.py\n' if ignored else 'ignored.tmp\n')
    approved=commit(root,'approved git ignore')
    env={'GITHUB_WORKSPACE':str(root),'GITHUB_SHA':approved,'JOBSIFT_INDEX_HCL_SELF_SERVICE_HEAD':approved}
    (root/'sitecustomize.py').write_text('raise RuntimeError("unapproved import")')
    with pytest.raises(ValueError):verify_source_checkout(env,at_approved_checkout=False)
    with pytest.raises(ValueError):verify_source_checkout(env,at_approved_checkout=True)

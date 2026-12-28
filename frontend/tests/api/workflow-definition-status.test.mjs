import assert from 'node:assert/strict';
import test from 'node:test';
import { registerHooks } from 'node:module';
registerHooks({ resolve(specifier, context, nextResolve) {
  if (['./workflow-definition-status','./targeted-paused-registration-server','./targeted-paused-registration-receipt','./provisioning-crypto'].includes(specifier)) return nextResolve(specifier+'.ts',context);
  return nextResolve(specifier,context);
}});
const { readOwnerWorkflowDefinitions } = await import('../../lib/workflow-definition-status-server.ts');
const { ownerWorkflowDefinitions } = await import('../../lib/workflow-definition-status.ts');

test('exact workflow configuration is bounded and only safe fields are projected', async () => {
  const seen=[];
  const result=await readOwnerWorkflowDefinitions('fixture-token',async (url, options) => {
    const current=ownerWorkflowDefinitions.find(item => url===`https://api.github.com/repos/NicoCipher/JobSift/actions/workflows/${item.file}`);
    assert.ok(current);assert.equal(options.redirect,'error');assert.equal(options.cache,'no-store');
    assert.equal(options.headers.Authorization,'Bearer fixture-token');seen.push(current.key);
    return Response.json({id:1,path:`.github/workflows/${current.file}`,state:current.key==='inventory'?'disabled_manually':'active',untrusted:'private string'});
  });
  assert.equal(seen.length,3);
  assert.equal(result[0].state,'disabled_manually');assert.equal(result[1].state,'active');
  assert.ok(result.every(row => Object.keys(row).sort().join(',') === 'key,observed_at,state'));
});

test('unknown and partial source state never imply disabled, active or ready', async () => {
  let seen=0;
  const result=await readOwnerWorkflowDefinitions('fixture',async (url) => {
    seen++;
    if (url.endsWith('refresh-live-inventory.yml'))return Response.json({id:1,path:'.github/workflows/other.yml',state:'active'});
    if (url.endsWith('live-source-discovery.yml'))return Response.json({id:1,path:'.github/workflows/live-source-discovery.yml',state:'future_state'});
    return new Response('x'.repeat(16*1024+1));
  });
  assert.equal(seen,3);assert.ok(result.every(row => row.state==='unknown' && row.observed_at===null));
  const empty=await readOwnerWorkflowDefinitions('',()=>assert.fail('no auth must not fetch'));
  assert.ok(empty.every(row => row.state==='unknown'));
});

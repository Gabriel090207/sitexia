import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';
import ts from 'typescript';
import { webcrypto } from 'node:crypto';
const read = path => readFileSync(new URL(path, import.meta.url), 'utf8');
const compile = source => ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2023, module: ts.ModuleKind.CommonJS } }).outputText;
const module = { exports: {} };
vm.runInNewContext(compile(read('../src/pages/FaceSwap/faceSwapPolling.ts')), { module, exports: module.exports, URL, setTimeout, clearTimeout, AbortController });
const helpers = module.exports;
const resultModule = { exports: {} };
vm.runInNewContext(compile(read('../src/pages/FaceSwap/faceSwapResult.ts')), {
    module: resultModule, exports: resultModule.exports, AbortController, setTimeout, clearTimeout,
    require: () => helpers,
});
const { resolveFaceSwapResult } = resultModule.exports;

const intentModule = { exports: {} };
vm.runInNewContext(compile(read('../src/pages/FaceSwap/faceSwapIntent.ts')), {
    module: intentModule, exports: intentModule.exports, URL, crypto: webcrypto,
    require: () => helpers,
});
const intents = intentModule.exports;
const { waitForFaceSwap } = helpers;
for (const field of ['status', 'taskStatus']) {
    for (const status of ['FAILED', 'UNKNOWN', 'unexpected', undefined]) {
        test(`${field}: stops on ${status}`, async () => {
            let calls = 0;
            await assert.rejects(waitForFaceSwap(async () => { calls++; return { [field]: status }; }, field, 'teste', 200, 0));
            assert.equal(calls, 1);
        });
    }
    test(`${field}: pending/running/succeeded`, async () => {
        const states = ['PENDING', 'RUNNING', 'SUCCEEDED'];
        assert.equal((await waitForFaceSwap(async () => ({ [field]: states.shift() }), field, 'teste', 200, 0))[field], 'SUCCEEDED');
    });
}
test('HTTP error stops polling without retry', async () => {
    let calls = 0;
    await assert.rejects(waitForFaceSwap(async () => { calls++; throw new Error('HTTP'); }, 'status', 'teste', 200, 0), /HTTP/);
    assert.equal(calls, 1);
});
for (const [name, fetch] of [['stalled', () => new Promise(() => {})], ['pending', async () => ({ status: 'PENDING' })]]) {
    test(`${name} request reaches deadline`, async () => {
        await assert.rejects(waitForFaceSwap(fetch, 'status', 'teste', 20, 0), /limite de espera/);
    });
}
const source = read('../src/pages/FaceSwap/FaceSwap.tsx');
const ast = ts.createSourceFile('FaceSwap.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
let handler;
function visit(node) {
    if (ts.isFunctionDeclaration(node) && node.name?.text === 'handleGenerateSwap') handler = node.getText(ast);
    ts.forEachChild(node, visit);
}
visit(ast);
assert.ok(handler);
function mediaResult(url, kind = 'image', taskId = '789') {
    return { taskId, status: 'SUCCEEDED', media: { url, kind } };
}
function prepare(overrides = {}) {
    const calls = [], errors = [], loading = [], results = [];
    const scope = {
        ...helpers, ...intents, resolveFaceSwapResult, AbortController, pollingController: { current: null }, generationInFlight: { current: false }, activeResult: null, privateImageUrl: "", pageMounted: { current: true }, resultUrl: '', canGenerate: true,
        auth: { currentUser: { uid: 'user' } },
        startSwapTask: (intent, original, services) => intents.startSwapTask(intent, original,
            { ...services, wait: (fetch, field, label) => waitForFaceSwap(fetch, field, label, 200, 0) }),
        user: { uid: 'user' }, selectedFile: {type:'image/png'}, fileUrl: 'https://firebasestorage.googleapis.com/v0/b/demo/o/face-swap%2Fuser%2Foriginal.png?token=secret', faceUrl: 'https://firebasestorage.googleapis.com/v0/b/demo/o/face-swap-faces%2Fuser%2Fface.png?token=secret', isVideo: false, isGif: false, videoDuration: 0,
        setIsGenerating: value => loading.push(value), setGenerationError: value => errors.push(value),
        setPrivateResult: value => { scope.presentation = value; }, setPrivateImageUrl: () => {},
        setResultUrl: value => results.push(value), window: { open() {} },
        getGenerationErrorMessage: (_error, fallback) => fallback,
        createMaterial: async () => { calls.push('material'); return { materialId: '123' }; },
        getMaterial: async () => ({ materialId: '123', status: 'SUCCEEDED', faces: [{ id: '456' }] }),
        createSwapTask: async () => { calls.push('task'); return { taskId: '789' }; },
        getSwapTask: async () => ({ taskId: '789', taskStatus: 'SUCCEEDED' }),
        getSwapResult: async () => mediaResult('https://example.com/result.png'),
        saveFaceSwapResult: async (_url,_uid,kind) => { calls.push('upload'); return {reference:'saved',mediaType:kind==='unknown'?'image':kind}; },
        createLibraryImage: async (...args) => { calls.push(['library', ...args]); },
        createLibraryVideo: async (...args) => { calls.push(['library-video', ...args]); return 'actual-library-id'; },
        findFaceSwapVideo: async () => null,
        waitForFaceSwap: (fetch, field, label, _timeout, _interval, options) => waitForFaceSwap(fetch, field, label, 200, 0, options),
        ...overrides,
    };
    scope.auth.currentUser = scope.user;
    vm.runInNewContext(compile(handler + '\nglobalThis.run = handleGenerateSwap;'), scope);
    return { scope, calls, errors, loading, results };
}
for (const [name, override, message, beforeTask] of [
    ['analysis failure', { getMaterial: async () => ({ status: 'FAILED' }) }, /Falha/, true],
    ['no faces', { getMaterial: async () => ({ materialId: '123', status: 'SUCCEEDED', faces: [] }) }, /Nenhum rosto/, true],
    ['invalid faces', { getMaterial: async () => ({ materialId: '123', status: 'SUCCEEDED', faces: [null, {}] }) }, /rosto válido/, true],
    ['HTTP error', { getMaterial: async () => { throw new Error('HTTP'); } }, /Não foi possível/, true],
    ['task failed', { getSwapTask: async () => ({ taskStatus: 'FAILED' }) }, /Falha/, false],
    ['invalid result', { getSwapResult: async () => ({}) }, /estado de resultado inválido/, false],
]) {
    test(`handler: ${name} clears loading and lock`, async () => {
        const state = prepare(override);
        await state.scope.run();
        assert.match(state.errors.at(-1), message);
        assert.deepEqual(state.loading, [true, false]);
        assert.equal(state.scope.generationInFlight.current, false);
        assert.ok(!state.calls.includes('upload'));
        if (beforeTask) assert.ok(!state.calls.includes('task'));
    });
}
for (const operation of ['saveFaceSwapResult', 'createLibraryImage']) {
    test(`handler: ${operation} failure preserves result`, async () => {
        const state = prepare({ [operation]: async () => { throw new Error('firebase'); } });
        await state.scope.run();
        assert.equal(state.results.length, 0);
        assert.match(state.errors.at(-1), /concluído.*biblioteca/);
        assert.equal(state.loading.at(-1), false);
    });
}
test('handler: concurrent clicks do not duplicate creation', async () => {
    const state = prepare();
    await Promise.all([state.scope.run(), state.scope.run()]);
    assert.equal(state.calls.filter(call => call === 'material').length, 1);
    assert.equal(state.calls.filter(call => call === 'task').length, 1);
});
test('handler: success preserves library arguments', async () => {
    const state = prepare();
    await state.scope.run();
    assert.deepEqual(state.loading, [true, false]);
    assert.deepEqual(state.results, []);
    assert.equal(state.scope.presentation.reference, 'saved');
    assert.equal(state.scope.presentation.kind, 'image');
    assert.deepEqual(state.calls.at(-1), ['library', 'user', 'saved', 'face-swap']);
    assert.equal(state.errors.at(-1), '');
});
const inputs = {
    original: 'https://firebasestorage.googleapis.com/v0/b/demo/o/face-swap%2Fuser%2Foriginal.png?token=original-secret',
    target: 'https://firebasestorage.googleapis.com/v0/b/demo/o/face-swap-faces%2Fuser%2Fface.png?token=face-secret',
    mediaType: 'image', duration: null,
};
for (const [status, code, message] of [
    [409, 'operation_pending_or_cancelled', /sem confirmação|cancelada/],
    [409, undefined, /conflito/], [422, undefined, /rejeitou/],
    [502, 'submission_unconfirmed', /reserva pode continuar/],
]) {
    test(`HTTP ${status}/${code} does not retry automatically`, async () => {
        let posts = 0;
        const state = prepare({ createSwapTask: async () => { posts++; throw { response: { status, data: { detail: { code } } } }; } });
        await state.scope.run();
        assert.equal(posts, 1);
        assert.match(state.errors.at(-1), message);
        assert.equal(state.loading.at(-1), false);
    });
}
test('API adapter sends Idempotency-Key header with unchanged body fields', async () => {
    const apiModule = { exports: {} };
    let args;
    vm.runInNewContext(compile(read('../src/api/swap.ts')), {
        module: apiModule, exports: apiModule.exports,
        require: () => ({ __esModule: true, default: { post: async (...values) => { args = values; return { data: { taskId: '789' } }; } } }),
    });
    const key = webcrypto.randomUUID();
    await apiModule.exports.createSwapTask('123', '456', inputs.target, 'image', null, key);
    assert.equal(args[0], '/swap/task');
    assert.equal(args[2].headers['Idempotency-Key'], key);
    assert.equal(args[1].material_id, '123');
});

for (const reference of [
    'https://firebasestorage.googleapis.com/v0/b/demo/o/users%2Fuser%2Fswaps%2Fimage.png?token=legacy',
    'https://firebasestorage.googleapis.com/v0/b/demo/o/users%2Fuser%2Fswaps%2Fimage.png',
]) test('private image presentation retains saved Firebase reference, not provider URL',async()=>{
    const state=prepare({saveFaceSwapResult:async()=>({reference,mediaType:"image"})});
    await state.scope.run();
    assert.equal(state.scope.presentation.reference,reference);
    assert.equal(state.scope.presentation.owner,state.scope.user);
    assert.equal(state.scope.presentation.kind,'image');
    assert.ok(!state.results.includes('https://example.com/result.png'));
    assert.deepEqual(state.calls.at(-1),['library','user',reference,'face-swap']);
});
test('library registration failure retains the saved reference for private display',async()=>{
    const state=prepare({createLibraryImage:async()=>{throw Error('Firestore');}});
    await state.scope.run();
    assert.equal(state.scope.presentation.reference,'saved');
    assert.match(state.errors.at(-1),/concluído e salvo.*biblioteca/);
});
test('upload failure does not register a nonexistent image',async()=>{
    const state=prepare({saveFaceSwapResult:async()=>{throw Error('Storage');}});
    await state.scope.run();
    assert.equal(state.scope.presentation.kind,'image');
    assert.equal(state.scope.presentation.reference,undefined);
    assert.ok(!state.calls.some(call=>Array.isArray(call)&&call[0]==='library'));
    assert.equal(state.calls.filter(call=>call==='task').length,1);
    assert.match(state.errors.at(-1),/não foi possível salvar/);
});
for(const change of ['logout','other-user','unmount'])test(`late result is not presented after ${change}`,async()=>{
    let finish;
    const state=prepare({getSwapResult:()=>new Promise(resolve=>{finish=resolve;})});
    const running=state.scope.run();
    while(!finish) await new Promise(resolve=>setTimeout(resolve,1));
    if(change==='unmount')state.scope.pageMounted.current=false;
    else state.scope.auth.currentUser=change==='logout'?null:{uid:'other'};
    finish(mediaResult('https://example.com/result.png'));await running;
    assert.equal(state.scope.presentation,undefined);
    assert.equal(state.results.length,0);
    assert.ok(!state.calls.includes('upload'));
});
test('video retains provider opening behavior without using image presentation',async()=>{
    const state=prepare({getSwapTask:async()=>({taskId:'789',taskStatus:'SUCCEEDED'}),
        getSwapResult:async()=>mediaResult('https://provider.invalid/output.mp4', 'video')});
    await state.scope.run();
    assert.equal(state.scope.presentation.kind,'video');
    assert.equal(state.results.length,0);
    assert.equal(state.scope.presentation.libraryItemId,'actual-library-id');
    assert.deepEqual(state.calls.at(-1),['library-video','user','saved','789','face-swap']);
});
test('ambiguous task output uses the media type validated by the save helper',async()=>{
    const state=prepare({getSwapResult:async()=>mediaResult('https://example.com/result', 'unknown')});
    await state.scope.run();
    assert.equal(state.scope.presentation.kind,'image');
    assert.equal(state.scope.presentation.reference,'saved');
    assert.equal(state.results.length,0);
});

test('private video playback receives actual ID returned by registration, never a fabricated task ID',async()=>{
    const url='https://provider.invalid/output.mp4';
    const state=prepare({getSwapTask:async()=>({taskId:'789',taskStatus:'SUCCEEDED'}),
        getSwapResult:async()=>mediaResult(url, 'video'),createLibraryVideo:async()=> 'firestore-random-document-id'});
    await state.scope.run();
    assert.equal(state.scope.presentation.libraryItemId,'firestore-random-document-id');
    assert.equal(state.scope.presentation.taskId,'789');
    assert.equal(state.scope.presentation.reference,'saved');assert.equal(state.results.length,0);
});
test('failed registration preserves video reference without granting playback',async()=>{
    const url='https://provider.invalid/output.mp4';
    const state=prepare({getSwapTask:async()=>({taskId:'789',taskStatus:'SUCCEEDED'}),getSwapResult:async()=>mediaResult(url, 'video'),
        createLibraryVideo:async()=>{throw Error('denied');}});
    await state.scope.run();
    assert.equal(state.scope.presentation.reference,'saved');assert.equal(state.scope.presentation.libraryItemId,undefined);
    assert.match(state.errors.at(-1),/concluído e salvo.*registro/);
});
test('Face Swap reuses native private player and removes provider playback fallback',()=>{
    assert.ok(source.includes('<PrivateLibraryVideo'));
    assert.ok(source.includes('itemId={activeResult.libraryItemId}'));
    assert.ok(source.includes('uid={activeResult.owner.uid}'));
    assert.ok(!source.includes('setResultUrl('));
    assert.ok(source.includes('<PrivateFaceSwapImage'));
    assert.ok(!source.includes('<video')); // One existing player/controller only.
});

for (const [mediaType, duration] of [['image', null], ['gif', null], ['video', 16]]) {
    test(`internal ${mediaType} submission arguments preserve current files and distinct idempotency keys`, async () => {
        const submitted = [], originals = [];
        const state = prepare({ isVideo: mediaType === 'video', isGif: mediaType === 'gif', videoDuration: duration,
            createMaterial: async url => { originals.push(url); return {materialId:'123'}; },
            createSwapTask: async (...args) => { submitted.push(args); return {taskId:'789'}; } });
        await state.scope.run();
        const firstOriginal = state.scope.fileUrl;
        state.scope.fileUrl = firstOriginal.replace('original.png', 'current.png');
        state.scope.faceUrl = state.scope.faceUrl.replace('face.png', 'current-face.png');
        await state.scope.run();
        assert.deepEqual(originals, [firstOriginal, state.scope.fileUrl]);
        assert.equal(submitted.length, 2);
        assert.notEqual(submitted[0][5], submitted[1][5]);
        assert.match(submitted[0][5], /^[0-9a-f-]{36}$/);
        assert.equal(submitted[1][2], state.scope.faceUrl.split('?')[0]);
        assert.equal(submitted[1][3], mediaType);
        assert.equal(submitted[1][4], duration);
    });
}
test('Face Swap has no persisted intentions, restoration, or recovery controls', () => {
    const flow = read('../src/pages/FaceSwap/faceSwapIntent.ts');
    assert.doesNotMatch(source + flow, /sessionStorage|localStorage|loadIntents|storeIntent|pendingIntents|sessionReady|recoverSwapTask|recupera|Recupera/);
    assert.equal(intents.loadIntents, undefined);
    assert.equal(intents.storeIntent, undefined);
    assert.equal(intents.recoverSwapTask, undefined);
});
test('submission failure sends once and clears the active lock', async () => {
    let posts = 0;
    const state = prepare({createSwapTask: async () => { posts++; throw Error('network'); }});
    await state.scope.run();
    assert.equal(posts, 1);
    assert.deepEqual(state.loading, [true, false]);
    assert.equal(state.scope.generationInFlight.current, false);
});

test('logout during material analysis prevents task submission', async () => {
    const state = prepare({ getMaterial: async () => {
        state.scope.auth.currentUser = null;
        return {materialId:'123', status:'SUCCEEDED', faces:[{id:'456'}]};
    } });
    await state.scope.run();
    assert.ok(!state.calls.includes('task'));
    assert.equal(state.scope.generationInFlight.current, false);
});

// Inspect the real JSX and execute its file handler without browser dependencies.
const attribute = (node, name) => node.attributes.properties.find(item => item.name?.getText(ast) === name);
const fileInputs = [];
function collectFileInputs(node) {
    if (ts.isJsxSelfClosingElement(node) && node.tagName.getText(ast) === 'input'
        && attribute(node, 'ref')?.initializer?.expression?.getText(ast) === 'fileInputRef') fileInputs.push(node);
    ts.forEachChild(node, collectFileInputs);
}
collectFileInputs(ast);
test('one file input stays outside selection/loading/preview branches and both buttons target it', () => {
    assert.equal(fileInputs.length, 1);
    const input = fileInputs[0];
    assert.equal(attribute(input, 'accept').initializer.text, 'image/*');
    assert.ok(ts.isJsxElement(input.parent));
    assert.match(input.parent.openingElement.getText(ast), /face-swap-upload-dropzone/);
    const branches = input.parent.children.find(child => ts.isJsxExpression(child)
        && child.expression && ts.isConditionalExpression(child.expression));
    assert.equal(branches.expression.condition.getText(ast), 'loadingFile');
    assert.match(branches.getText(ast), /!fileUrl/);
    const buttons = [];
    function collect(node) {
        if (ts.isJsxElement(node) && node.openingElement.tagName.getText(ast) === 'button') buttons.push(node);
        ts.forEachChild(node, collect);
    }
    collect(branches);
    assert.equal(buttons.length, 2);
    let clicks = 0;
    for (const button of buttons) {
        const handler = attribute(button.openingElement, 'onClick').initializer.expression.getText(ast);
        vm.runInNewContext(compile(`(${handler})();`), { fileInputRef: { current: { click: () => clicks++ } } });
    }
    assert.equal(clicks, 2);
});
function uploadHandler(authorized = true) {
    const calls = [];
    const scope = {
        canUpload: () => authorized, user: {uid:'user'},
        setGenerationError: value => calls.push(['error',value]),
        setLoadingFile: value => calls.push(['loading',value]),
        setSelectedFile: file => calls.push(['selected',file]),
        getVideoDuration: async () => 16,
        setVideoDuration: value => calls.push(['duration',value]),
        uploadScopedFile: async (...args) => { calls.push(['upload',...args]); return 'uploaded'; },
        setFileUrl: value => calls.push(['url',value]),
    };
    const handler = attribute(fileInputs[0], 'onChange').initializer.expression.getText(ast);
    vm.runInNewContext(compile(`globalThis.change = ${handler};`), scope);
    return {change:scope.change,calls};
}
for (const type of ['image/png','image/gif','image/jpeg','image/webp']) test(`file selection and replacement preserve upload handling: ${type}`, async () => {
    const {change,calls} = uploadHandler();
    const file = {type};
    const input = {files:[file],value:'selected-file'};
    await change({target:input,currentTarget:input});
    assert.equal(input.value,''); // A subsequent choice of the same file can emit change.
    assert.deepEqual(calls, [['loading',true],['selected',file],['duration',type.startsWith('video/')?16:0],
        ['upload',file,'face-swap','user'],['url','uploaded'],['loading',false]]);
    input.files = [{type:'image/jpeg'}];
    await change({target:input,currentTarget:input});
    assert.equal(calls.filter(call=>call[0]==='upload').length,2);
    assert.equal(calls.filter(call=>call[0]==='selected').at(-1)[1],input.files[0]);
});
test('cancelled file selection leaves current application state untouched', async () => {
    const {change,calls} = uploadHandler();
    const input = {files:[],value:''};
    await change({target:input,currentTarget:input});
    assert.deepEqual(calls,[]);
});
test('unauthorized file selection cannot start an upload or replace application state', async () => {
    const {change,calls} = uploadHandler(false);
    const input = {files:[{type:'image/png'}],value:'file'};
    await change({target:input,currentTarget:input});
    assert.deepEqual(calls,[]);
});

for (const kind of ['image', 'video']) test(`handler: transient task GET resumes ${kind} result without another POST or duplicate save`, async () => {
    let gets = 0;
    const ids = [];
    const url = 'https://example.com/result';
    const state = prepare({
        isVideo: kind === 'video', videoDuration: kind === 'video' ? 5 : 0,
        waitForFaceSwap: (fetch, field, label, _timeout, _interval, options) => waitForFaceSwap(fetch, field, label, 20000, 0, options),
        getSwapTask: async id => {
            ids.push(id);
            if (++gets === 1) throw { response: { status: 503 } };
            return { taskId: id, taskStatus: gets === 2 ? 'RUNNING' : 'SUCCEEDED' };
        },
        getSwapResult: async () => mediaResult(url, kind),
    });
    await state.scope.run();
    assert.deepEqual(ids, ['789', '789', '789']);
    assert.equal(state.calls.filter(call => call === 'task').length, 1);
    assert.equal(state.calls.filter(call => call === 'upload').length, 1);
    assert.equal(state.calls.filter(call => Array.isArray(call) && call[0].startsWith('library')).length, 1);
    assert.equal(state.scope.presentation.kind, kind);
    assert.equal(state.errors.at(-1), '');
});

for (const kind of ['image', 'video']) test(`handler: result recovery for ${kind} never recreates or duplicates upload/library writes`, async () => {
    let requests = 0;
    const ids = [];
    const failures = kind === 'image' ? 1 : 2;
    const state = prepare({
        isVideo: kind === 'video', videoDuration: kind === 'video' ? 5 : 0,
        getSwapTask: async () => ({ taskId: '789', taskStatus: 'SUCCEEDED' }),
        getSwapResult: async (id, signal) => {
            ids.push(id);
            assert.equal(signal.aborted, false);
            if (++requests <= failures) throw {response:{status:502,data:{detail:{code:'face_swap_result_unavailable',message:'Não foi possível consultar o resultado do Face Swap.'}}}};
            return mediaResult('https://example.com/result.png?signature=renewed', kind, id);
        },
    });
    await state.scope.run();
    assert.equal(requests, failures + 1);
    assert.ok(ids.every(id => id === '789'));
    assert.equal(state.calls.filter(call => call === 'task').length, 1);
    assert.equal(state.calls.filter(call => call === 'material').length, 1);
    assert.equal(state.calls.filter(call => call === 'upload').length, 1);
    assert.equal(state.calls.filter(call => Array.isArray(call) && call[0].startsWith('library')).length, 1);
    assert.equal(state.scope.presentation.kind, kind);
    assert.equal(state.errors.at(-1), '');
});
for (const failure of ['saveFaceSwapResult', 'createLibraryImage']) test(`handler: ${failure} error never restarts result resolution or saving`, async () => {
    let requests = 0, writes = 0;
    const state = prepare({
        getSwapResult: async () => { requests++; return mediaResult('https://example.com/result.png'); },
        [failure]: async () => { writes++; throw new Error('storage error'); },
    });
    await state.scope.run();
    assert.equal(requests, 1); assert.equal(writes, 1);
    assert.equal(state.calls.filter(call => call === 'task').length, 1);
});
test('result API adapter retains task ID and forwards cancellation signal', async () => {
    const adapter = {exports:{}};
    let args;
    vm.runInNewContext(compile(read('../src/api/swap.ts')), {
        module:adapter, exports:adapter.exports,
        require:()=>({__esModule:true,default:{post:async(...values)=>{args=values;return {data:mediaResult('https://example.com/result.png')};}}}),
    });
    const controller = new AbortController();
    await adapter.exports.getSwapResult('789',controller.signal);
    assert.equal(args[0],'/swap/result');
    assert.equal(args[1].task_id,'789');
    assert.equal(Object.keys(args[1]).length,1);
    assert.equal(args[2].signal,controller.signal);
});


for (const type of ['video/mp4','video/webm','application/octet-stream','']) test(`image-only page rejects unsupported file before upload: ${type}`, async () => {
    const {change,calls}=uploadHandler();
    const input={files:[{type}],value:'file'};
    await change({target:input,currentTarget:input});
    assert.equal(input.value,'');
    assert.equal(calls.length,1);
    assert.equal(calls[0][0],'error');
    assert.match(calls[0][1],/Selecione uma imagem/);
});
test('stale video selection cannot create a Face Swap even with a stale enabled flag',async()=>{
    const state=prepare({selectedFile:{type:'video/mp4'},isVideo:true,videoDuration:16,canGenerate:true});
    await state.scope.run();
    assert.equal(state.calls.length,0);
    assert.equal(state.loading.length,0);
});
test('image-only selection preserves internal video support and the mobile spacing styles',()=>{
    assert.doesNotMatch(source,/accept="image\/\*,video\/\*"|imagem ou vídeo/);
    assert.ok(source.includes('privateResult.kind !== "video"'));
    assert.ok(source.includes('if (selectedFile && !selectedFile.type.startsWith("image/"))'));
    assert.ok(source.includes('const [selectedFile, setSelectedFile] = useState<File | null>(null)'));
    assert.ok(source.includes('createLibraryVideo'));
});

test('normalized material selects the first face without changing decimal IDs', async () => {
    const materialId = '1234567890123456789';
    const taskId = '9876543210987654321';
    const firstFace = '9223372036854775807';
    const intent = { key: 'intent-1', target: 'target', mediaType: 'image', duration: null };
    const submitted = [];
    const result = await intents.startSwapTask(intent, 'original', {
        createMaterial: async () => ({ materialId }),
        getMaterial: async id => {
            assert.equal(id, materialId);
            return { materialId, status: 'SUCCEEDED', faces: [{ id: firstFace }, { id: '702' }] };
        },
        createSwapTask: async (...args) => {
            submitted.push(args);
            return { taskId, taskStatus: 'PENDING', generationId: 'local-generation' };
        },
        wait: load => load(),
    });
    assert.equal(result, taskId);
    assert.deepEqual(submitted, [[materialId, firstFace, 'target', 'image', null, 'intent-1']]);
});

test('material errors retain safe analysis feedback without trusting the response message', () => {
    for (const [code, message] of [
        ['face_swap_invalid_material_status', 'O serviço retornou um estado inesperado durante a análise do material.'],
        ['face_swap_invalid_faces', 'O serviço retornou dados de rostos inválidos.'],
        ['face_swap_no_valid_face', 'O serviço não retornou nenhum rosto válido para a substituição.'],
    ]) {
        assert.equal(intents.swapOperationError({
            response: { status: 502, data: { detail: { code, message: 'private-diagnostic' } } },
        }), message);
    }
});

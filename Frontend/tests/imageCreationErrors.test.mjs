import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';
import ts from 'typescript';
const module={exports:{}};
vm.runInNewContext(ts.transpileModule(readFileSync(new URL('../src/utils/generationErrors.ts',import.meta.url),'utf8'),{
    compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2023},
}).outputText,{module,exports:module.exports,Error,TypeError,require:()=>({isAxiosError:error=>error?.isAxiosError===true})});
const message=module.exports.getGenerationErrorMessage;
for(const [status,detail]of [
    [502,'O provedor não aceitou a solicitação de geração de imagem.'],
    [503,'O provedor não aceitou a solicitação, mas não foi possível confirmar a liberação da reserva. Não inicie outra geração para substituir esta tentativa.'],
    [502,'Não foi possível confirmar a criação da imagem. A tarefa ou reserva pode existir. Não inicie outra geração para substituir esta tentativa.'],
])test(`image creation HTTP ${status} exposes only controlled application detail`,()=>{
    assert.equal(message({isAxiosError:true,response:{status,data:{detail}}},'fallback'),detail);
});
test('untrusted provider text and unknown codes remain hidden',()=>{
    for(const detail of ['private-prompt private-token',{code:'unknown',message:'private-token'}]){
        const result=message({isAxiosError:true,response:{status:502,data:{detail}}},'fallback');
        assert.equal(result,'O serviço de geração está temporariamente indisponível. Tente novamente em alguns instantes.');
        assert.doesNotMatch(result,/private/);
    }
});

test('image task failures keep known feedback and discard raw diagnostics',()=>{
    const taskMessage=module.exports.getImageTaskFailureMessage;
    assert.equal(taskMessage('private-token'),module.exports.imageGenerationFallback);
    assert.equal(taskMessage(undefined),'A geração da imagem falhou.');
    const safe=taskMessage('no face detected in the input image: private-token');
    assert.equal(message(new Error(safe),'fallback'),'Nenhum rosto foi detectado na imagem enviada.');
});

const creationMessage=module.exports.getImageCreationErrorMessage;
for (const [status, code, expected] of [
    [502, 'image_creation_rejected', 'O serviço não aceitou a solicitação de geração de imagem.'],
    [503, 'image_release_unconfirmed', 'Não foi possível confirmar a liberação da reserva. Não inicie outra geração para substituir esta tentativa.'],
    [502, 'image_creation_unconfirmed', 'Não foi possível confirmar a criação da imagem. A tarefa ou reserva pode existir. Não inicie outra geração para substituir esta tentativa.'],
    [502, 'image_invalid_creation_response', 'A API não retornou uma tarefa de geração válida.'],
    [500, 'image_task_link_unconfirmed', 'A tarefa foi criada, mas não foi possível confirmar seu vínculo. Não inicie outra geração para substituir esta tentativa.'],
]) test(`image creation recognizes ${code} using a controlled message`,()=>{
    const error={isAxiosError:true,response:{status,data:{detail:{code,message:'private-diagnostic'}}}};
    assert.equal(creationMessage(error),expected);
    assert.notEqual(message(error,'fallback'),expected);
});

test('image creation retains legacy feedback and safely falls back for unknown details',()=>{
    const legacy='O provedor não aceitou a solicitação de geração de imagem.';
    const failure=detail=>({isAxiosError:true,response:{status:502,data:{detail}}});
    assert.equal(creationMessage(failure(legacy)),legacy);
    assert.equal(creationMessage(failure({code:'unknown',message:'private-diagnostic'})),
        'O serviço de geração está temporariamente indisponível. Tente novamente em alguns instantes.');
});

test('image task codes preserve specific feedback and ignore unknown diagnostic text', () => {
    const taskFailure = module.exports.getImageTaskFailureCodeMessage;
    assert.equal(taskFailure('image_no_face_detected'), 'Nenhum rosto foi detectado na imagem enviada.');
    for (const code of ['image_generation_failed', 'private-diagnostic', undefined]) {
        assert.equal(taskFailure(code), 'Não foi possível concluir a geração de imagens.');
    }
});

for (const [code, expected] of [
    ['image_task_unavailable', 'Não foi possível consultar a tarefa de geração de imagens.'],
    ['image_invalid_task', 'O serviço retornou uma tarefa de geração de imagens inválida.'],
    ['image_financial_finalization_unconfirmed', 'Não foi possível confirmar a finalização financeira. Consulte novamente a mesma tarefa e não inicie outra geração para substituí-la.'],
    ['image_results_unavailable', 'A API não retornou a imagem gerada.'],
    ['image_result_url_invalid', 'A API retornou uma URL de imagem inválida.'],
    ['external-code', undefined],
]) test(`image query maps ${code} without using server text or changing shared handling`, () => {
    const failure = {isAxiosError:true, response:{status:502, data:{detail:{code,message:'private-diagnostic'}}}};
    assert.equal(module.exports.getImageTaskQueryErrorMessage(failure), expected);
    assert.equal(message(failure, 'fallback'), 'O serviço de geração está temporariamente indisponível. Tente novamente em alguns instantes.');
});

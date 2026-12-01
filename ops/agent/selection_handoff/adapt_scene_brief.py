from pathlib import Path
import sys
from action_io import checked_json,compact
from media_tools import read,save
from model_request import Gateway

def project(root):
    g=Gateway(root);g.set_budget('project',2,20000)
    original=read(root/'reference.json')
    q="""把参考观察改写成在另一套动画素材库里找场景的任务。请区分拍摄事实、要由画面独立成立的场景功能/人物位置关系/对话方式、后期可用对白表达的梗。保留与原场景等价的空间功能及两人相对关系，不能降成任意两个人同框。在源片里必须看得出第一人对第二人讲话、第二人确实回答。原人物种、服装颜色、演员性别、原话、表情不必相同。列出几种视觉上能看出原关系的替代表现，不猜具体演员。检索词用常见动画库角色与动作术语，避免用原作专名和古装剧专属称谓。JSON: scenes, roles, exchange, required, flexible, queries(8个短词组合)。简短。参考观察："""+compact(original)
    data=checked_json(g,'project',q,lambda x:all(x.get(k) for k in ('scenes','roles','exchange','required','flexible','queries')),limit=1400)
    save(root/'reference-transfer.json',data)
if __name__=='__main__':project(Path(sys.argv[1]))

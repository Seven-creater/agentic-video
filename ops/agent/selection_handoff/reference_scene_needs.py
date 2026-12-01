"""Derive scene, casting and reciprocal dialogue evidence from the reference alone."""
import sys
from pathlib import Path
from action_io import checked_json
from media_tools import save
from model_request import Gateway

def needs(root,ref):
    g=Gateway(root);g.set_budget("need",3,55000)
    p="""你负责为动画改编选择能演出参考的实拍/动画原素材，先只看这个参考片。分析一场戏的空间和两人的位置关系，原片几处换地点而非换镜头；区分人物身份与人物之间实际表现的关系，谁对谁说、另一人怎样回应。写哪些元素可换，哪些一旦换了则观众看不懂人物关系或场景功能。后续要尽量让场景、人物关系、双方真实对话都对得上；无充足素材可以报缺。另写用于检索动画目录的多种不同的短词组合，尽量用动画画面描述常见词，包含场景、角色关系、双方说话或反打的线索。不要点动画作品、演员或候选。输出 JSON，字段 scenes、roles、exchange、required、flexible、queries。queries 为6至12组查询字符串，其余以短句或简短列表表示。"""
    v=checked_json(g,'need',p,lambda x:all(x.get(k) for k in ['scenes','roles','exchange','required','flexible']) and isinstance(x.get('queries'),list) and all(isinstance(s,str) and s for s in x['queries']),[ref],limit=1600)
    save(root/'reference.json',v)
if __name__=='__main__':needs(Path(sys.argv[1]),Path(sys.argv[2]))

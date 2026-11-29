from ops.agent.cut_draft import CutDraft, legal_ranges


def test_preserve_other_slots_and_patch_conflicting_action():
    source = {'start':0,'source_sha':'f','frames':100}
    data = {'pool':{'shot':source,'alias':source},'protected':[['f',12,18]]}
    slots = [{'id':i,'length':10} for i in (1,2,3)]
    draft = CutDraft(data,slots,[])
    def row(slot,off,shot='shot'):
        return {'slot':slot,'shot':shot,'offset':off}
    cuts,reply=draft.apply([row(1,9),row(2,13,'alias'),row(3,41)],0)
    assert cuts is None and reply['kept']==[1,3]
    assert reply['errors']==[{'slot':2,'window':'alias','code':'used_action','conflicts':[[1,12,18]],
                             'available_offsets':[[0,2],[18,90]]}]
    assert draft.apply([row(2,30)],0)[1]['code']=='stale_draft'
    cuts,_=draft.apply([row(2,41)],1)
    assert [v['offset'] for v in cuts]==[9,41,41]


def test_checked_integer_ranges_cover_exactly_source_and_prior_actions():
    source={'start':10,'source_sha':'f','frames':24}
    used=[('f',306,310,1),('f',313,315,3),('other',300,324,8)]
    for length in range(1,27):
        spans=legal_ranges(source,length,used)
        actual={i for a,b in spans for i in range(a,b+1)}
        expected={i for i in range(25-length) if all(
            ident!='f' or i+300>=b or i+300+length<=a for ident,a,b,_ in used)}
        assert expected==actual

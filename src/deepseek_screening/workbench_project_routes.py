"""Workbench project routes for acquisition, attachments, decisions and delivery."""
import base64
import urllib.parse


def get_project_route(send, path, query, workspace, pid, acquisition, supplementary, port):
    if path == '/api/final-decisions':
        from .final_decisions import snapshot
        send(snapshot(workspace))
    elif path == '/api/acquisition/environment':
        send(acquisition.environment())
    elif path == '/api/acquisition/status':
        send(acquisition.status(pid, include_intake=query.get('include_intake') == ['1']))
    elif path == '/api/acquisition/missing-pdfs.xlsx':
        from .missing_pdf_export import export_missing_pdf_xlsx
        content=export_missing_pdf_xlsx(workspace,f'http://127.0.0.1:{port}')
        filename=urllib.parse.quote(pid+'_缺失PDF清单.xlsx')
        send(content,kind='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition':"attachment; filename*=UTF-8''"+filename})
    elif path == '/api/supplementary':
        sid = query.get('sid', [''])[0]
        send(supplementary.get(pid, sid) if sid else supplementary.list(pid))
    elif path == '/api/materials':
        send(supplementary.preparation_materials(pid, query.get('source_id', [''])[0]))
    else:
        return False
    return True


def post_project_route(send, path, data, workspace, pid, acquisition, supplementary):
    if path == '/api/acquisition/start':
        result=acquisition.start(pid,data.get('channels'),data.get('retry') is True)
    elif path == '/api/acquisition/pause':
        result=acquisition.pause(pid)
    elif path == '/api/acquisition/manual-complete':
        result=acquisition.complete_manual_download(pid)
    elif path == '/api/supplementary/manual-complete':
        result=supplementary.complete_manual_download(pid)
    elif path == '/api/supplementary/start':
        result=supplementary.start(pid,data.get('source_ids'),data.get('mode','audit'))
    elif path == '/api/supplementary/content/prepare':
        if supplementary.content_review.active.get(pid):raise ValueError('附件判读正在运行，请先暂停')
        prepared=supplementary.content_review.prepare(pid,persist=False)
        result={'plan_id':prepared['id'],'summary':prepared['summary']}
    elif path == '/api/supplementary/content/start':
        result=supplementary.content_review.start(pid,data.get('source_ids'),data.get('authorize') is True,
            data.get('budget_cny',data.get('budget_usd','5')),data.get('max_requests',1000),renew_budget=data.get('renew_budget') is True,
            file_sha256s=data.get('file_sha256s'),mode=data.get('mode','pending'))
    elif path == '/api/supplementary/content/pause':
        result=supplementary.content_review.pause(pid)
    elif path == '/api/supplementary/content/revalidate':
        if data.get('scope')=='confirmations':
            from .offline_attachment_revalidation import revalidate_confirmations
            result=revalidate_confirmations(supplementary.content_review,pid,data.get('apply') is True)
        else:result=supplementary.content_review.revalidate_saved(pid,data.get('apply') is True)
    elif path == '/api/supplementary/pause':
        result=supplementary.pause(pid)
    elif path == '/api/supplementary/add':
        result=supplementary.add_item(pid,data.get('source_id'),data.get('name'),
                                       data.get('source_page',''),data.get('file_url',''))
    elif path == '/api/supplementary/upload':
        result=supplementary.upload(pid,data.get('source_id'),data.get('item_id'),
                                    data.get('name',''),base64.b64decode(data['content'],validate=True))
    elif path == '/api/supplementary/bind-path':
        result=supplementary.bind_path(pid,data.get('source_id'),data.get('item_id'),data.get('path'))
    elif path == '/api/supplementary/adjust':
        result=supplementary.adjust_item(pid,data.get('source_id'),data.get('item_id'),data.get('action'),data.get('target_source_id'))
    elif path == '/api/supplementary/review':
        result=supplementary.review(pid,data.get('source_id'),data.get('item_id'),
                                    data.get('classification'),data.get('evidence',''),
                                    data.get('publisher_review'),data.get('publisher_url',''),
                                    origin=data.get('origin','manual'),
                                    evidence_item_id=data.get('evidence_item_id'))
    elif path == '/api/supplementary/obtainability':
        result=supplementary.set_obtainability(pid,data.get('source_id'),data.get('item_id'),
                                              data.get('status'),data.get('reason',''))
    elif path == '/api/final-decision':
        if acquisition.active.get(pid):raise ValueError('资料获取运行中，请结束后保存最终决定')
        from .final_decisions import save
        result = save(workspace,data,confirmation_method=data.get('confirmation_method','local_interface'))
    elif path in ('/api/delivery/check','/api/delivery/freeze','/api/delivery/submitted'):
        if (acquisition.active.get(pid) or supplementary.active.get(pid) or
                supplementary.classifying.get(pid) or supplementary.content_review.active.get(pid)):
            raise ValueError('资料获取或核查运行中，请完成后处理交付')
        from .delivery import check, freeze, confirm_submitted
        operation = {'/api/delivery/check':check,'/api/delivery/freeze':freeze,
                     '/api/delivery/submitted':confirm_submitted}[path]
        result = operation(workspace,data)
    elif path == '/api/external-check':
        from .external_checks import save
        result=save(workspace,data)
    else:
        return False
    send(result)
    return True

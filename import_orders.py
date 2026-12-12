"""Read the two order-import worksheets and map them to test records."""
from datetime import date, datetime, time
from io import BytesIO
from zipfile import ZipFile

CLEAN_TYPES = dict(zip(
    ('长租退租清洁','直销短租清洁','直销短租清洁+软装布置','Airbnb清洁','软装布置'),
    ('长租退租','直销短租','直销短租清洁+软装布置','Airbnb','软装布置')))


def read_rows(contents, kind):
    from openpyxl import load_workbook
    with ZipFile(BytesIO(contents)) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > 40_000_000:
            raise ValueError('解压后的表格过大')
    book = load_workbook(BytesIO(contents), read_only=True, data_only=True)
    try:
        title = {'home':'短租房源','short':'短租订单','clean':'清洁布置订单'}[kind]
        if title not in book.sheetnames:
            raise ValueError(f'找不到「{title}」工作表')
        rows = book[title].values
        headers = next(rows, ())
        required = {'home':'房源类型','short':'订单来源','clean':'订单类型'}[kind]
        if '房源地址' not in headers or required not in headers:
            raise ValueError('表头与导入模板不一致')
        result=[]
        for number, values in enumerate(rows,2):
            if number > 2001:
                raise ValueError('每次最多处理 2000 行')
            if not any(value is not None and value != '' for value in values):
                continue
            row={key:normalize(value) for key,value in zip(headers,values) if isinstance(key,str)}
            result.append({'line':number,'row':row})
        return result
    finally:
        book.close()


def normalize(value):
    if isinstance(value,datetime):
        return value.date().isoformat() if value.time()==time() else value.isoformat(timespec='minutes')
    if isinstance(value,date):
        return value.isoformat()
    if isinstance(value,time):
        return value.isoformat(timespec='minutes')
    return str(value).strip() if value is not None else ''


def clean_order(row, server):
    order_type=CLEAN_TYPES.get(row['订单类型'],row['订单类型'])
    if order_type not in server.TYPES:
        raise ValueError('订单类型无效')
    status=row['订单状态']
    if status not in ('待派单','已排班','清洁中','待验收','已完成','待返工','已取消'):
        raise ValueError('订单状态无效')
    def slot(prefix):
        day,hour=row.get(prefix+'日期',''),row.get(prefix+'时间','')
        if not day and not hour:
            return ''
        return datetime.fromisoformat(day+'T'+hour).isoformat(timespec='minutes')
    checkout=slot('可进场')
    if not all((checkout,row.get('房源地址'),row.get('区域'),row.get('户型'))):
        raise ValueError('房源地址、区域、户型、可进场时间为必填')
    order=dict(role='tenant' if row.get('下单来源')=='租客下单' else 'cm',
               property=row['房源地址'],region=row['区域'],layout=row['户型'].lower(),
               type=order_type,status=status,checkout=checkout,checkin=slot('下一位住客入住'),
               start=slot('计划开工'),end=slot('计划完工'),team=row.get('清洁团队',''),history=[],issue='')
    for field,label in {'tenantName':'租客姓名','phone':'租客联系电话','price':'商定金额','paymentStatus':'支付情况',
                        'keyPickup':'取钥匙方式','keyNote':'取钥匙备注','keyReturn':'还钥匙方式','keyReturnNote':'还钥匙备注','notes':'备注'}.items():
        order[field]=row.get(label,'')
    if row.get('是否进家具家电') in ('是','否','yes','no'):
        order['furniture']='yes' if row['是否进家具家电'] in ('是','yes') else 'no'
    return order

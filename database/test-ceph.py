import os
import boto3
from sqlalchemy import create_engine, text
import random
from botocore.config import Config
# ==========================================
# 1. 配置您的真实连接信息
# ==========================================
# PostgreSQL 配置 (注意端口是 5433)
PG_USER = "postgres"
PG_PASSWORD = "123"  # 【需要替换】您 run docker 时设置的密码
PG_HOST = "127.0.0.1"
PG_PORT = "5433"
PG_DB = "datasets"

# Ceph RGW (S3) 配置
CEPH_ENDPOINTS = [
    "http://192.168.201.21:7480",
    "http://192.168.201.22:7480",
    "http://192.168.201.23:7480"
] # 【需要替换】您的 Ceph IP 和端口
CEPH_ACCESS_KEY = "JQ822P5KNP69KB67AG9L"        # 【需要替换】
CEPH_SECRET_KEY = "NdBMDHrPeszCuUZeEEDFgaO4MKROVuACB7kVnE9c"        # 【需要替换】
BUCKET_NAME = "robotics-datasets"          # 您的数据集存储桶

# ==========================================
# 2. 初始化连接客户端
# ==========================================
# 连接 PostgreSQL
engine = create_engine(f'postgresql://{PG_USER}:{PG_PASSWORD}@{PG_HOST}:{PG_PORT}/{PG_DB}')

# 连接 Ceph S3
def get_ceph_client():
    """每次调用时，随机挑选一个健康的节点建立连接"""
    
    # 随机选择一个节点 (也可以写复杂的轮询逻辑)
    selected_endpoint = random.choice(CEPH_ENDPOINTS)
    
    # 配置 boto3 连接参数 (设置重试机制，防止选到的节点刚好网络波动)
    my_config = Config(
        retries = {
            'max_attempts': 3,
            'mode': 'standard'
        }
    )

    client = boto3.client(
        's3',
        endpoint_url=selected_endpoint,
        aws_access_key_id=CEPH_ACCESS_KEY,
        aws_secret_access_key=CEPH_SECRET_KEY,
        config=my_config
    )
    
    return client, selected_endpoint

# =============== 在您的爬虫或 UI 代码中使用 ===============
s3_client, current_node = get_ceph_client()
print(f"🔗 本次请求分配到了 Ceph 节点: {current_node}")

def setup_database():
    """初始化数据库表结构（如果还没建的话）"""
    create_table_sql = """
    CREATE TABLE IF NOT EXISTS datasets_catalog (
        id SERIAL PRIMARY KEY,
        dataset_name VARCHAR(100) NOT NULL,
        file_name VARCHAR(255) NOT NULL,
        s3_path VARCHAR(500) UNIQUE NOT NULL,
        file_size_bytes BIGINT,
        download_status VARCHAR(50) DEFAULT 'PENDING',
        metadata JSONB,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    with engine.connect() as conn:
        conn.execute(text(create_table_sql))
        conn.commit()
    print("✅ PostgreSQL 表结构检查/初始化完成！")


def init_bucket():
    # 1. 查询当前 Ceph 里已经有哪些桶了
    existing_buckets = [b['Name'] for b in s3_client.list_buckets().get('Buckets', [])]
    print(f"当前 Ceph 中已有的桶: {existing_buckets}")

    # 2. 如果我们的目标桶不存在，就自动创建它
    if BUCKET_NAME not in existing_buckets:
        print(f"正在创建新的存储桶: {BUCKET_NAME} ...")
        s3_client.create_bucket(Bucket=BUCKET_NAME)
        print("✅ 创建成功！")
    else:
        print(f"✅ 存储桶 {BUCKET_NAME} 已经存在，可以直接使用。")



def upload_and_record_test_file():
    """模拟下载了一个文件，并入库"""
    # 1. 随便在本地生成一个测试文件
    test_file_path = "dummy_dataset_chunk.txt"
    with open(test_file_path, "w") as f:
        f.write("This is a test file representing a 10GB HDF5 dataset chunk.")
    
    file_size = os.path.getsize(test_file_path)
    dataset_name = "DROID_TEST"
    file_name = "dummy_dataset_chunk.txt"
    s3_object_key = f"{dataset_name}/{file_name}"
    s3_full_path = f"s3://{BUCKET_NAME}/{s3_object_key}"

    try:
        # 步骤 A：先确保 Ceph 里面有这个桶 (Bucket)
        try:
            s3_client.head_bucket(Bucket=BUCKET_NAME)
        except:
            s3_client.create_bucket(Bucket=BUCKET_NAME)
            print(f"🪣 创建了新的 Ceph Bucket: {BUCKET_NAME}")

        # 步骤 B：把文件传到 Ceph RGW
        print(f"🚀 正在上传文件到 Ceph: {s3_full_path}")
        s3_client.upload_file(test_file_path, BUCKET_NAME, s3_object_key)
        print("✅ Ceph 上传成功！")

        # 步骤 C：把元数据存入 PostgreSQL
        print("📝 正在将路径写入 PostgreSQL 数据库...")
        with engine.connect() as conn:
            meta_info = '{"sensor": "rgb", "robot": "test_bot"}'
            sql = text("""
                INSERT INTO datasets_catalog 
                (dataset_name, file_name, s3_path, file_size_bytes, download_status, metadata) 
                VALUES (:d_name, :f_name, :s_path, :size, 'COMPLETED', :meta)
                ON CONFLICT (s3_path) DO NOTHING;
            """)
            conn.execute(sql, {
                "d_name": dataset_name, "f_name": file_name, 
                "s_path": s3_full_path, "size": file_size, 
                "meta": meta_info
            })
            conn.commit()
        print("✅ PostgreSQL 记录写入成功！全流程打通！")

    except Exception as e:
        print(f"❌ 流程出错: {e}")
    finally:
        # 打扫战场，删掉本地测试文件
        if os.path.exists(test_file_path):
            os.remove(test_file_path)

if __name__ == "__main__":
# 1. 检查并初始化 PostgreSQL 表结构
    setup_database()
    
    # 2. 检查并初始化 Ceph 存储桶
    init_bucket()
    
    # 3. 执行测试文件的模拟下载与双写入湖
    upload_and_record_test_file()

import asyncio
from gateway.mcp_pool import MCPConnectionPool

SAMPLES=[
    ("billing","get_invoice",{"invoice_id":"INV-00042"}),
    ("billing","revenue_summary",{}),
    ("orders","order_statistics",{}),
    ("crm","customer_summary",{"customer_id":"C0001"}),
    ("crm","search_customers",{"query":"Hiro Garcia","limit":10}),
    ("inventory","inventory_summary",{"warehouse":"Chennai"}),
    ("billing","list_invoices",{"status":"paid"})
]

def inspect(value,depth=0):
    if isinstance(value,dict):
        print("Type: dict")
        print("Keys:",list(value.keys()))
        for k,v in value.items():
            if isinstance(v,list):
                print(f"{k}: list, length={len(v)}")
                if v:
                    print(f"{k}[0] keys:",list(v[0].keys()) if isinstance(v[0],dict) else type(v[0]).__name__)
            elif isinstance(v,dict):
                print(f"{k}: dict, keys={list(v.keys())}")
            elif isinstance(v,(str,int,float,bool)) or v is None:
                print(f"{k}: {v}")
    elif isinstance(value,list):
        print("Type: list, length:",len(value))
        if value:
            print("First item:",list(value[0].keys()) if isinstance(value[0],dict) else type(value[0]).__name__)
    else:
        print("Type:",type(value).__name__)

async def main():
    pool=MCPConnectionPool("gateway/servers.real.yaml")
    await pool.connect_all()
    try:
        for server,tool,args in SAMPLES:
            print(f"\n--- {server}.{tool} ---")
            result=await pool.call_tool(server,tool,args)
            inspect(result)
    finally:
        await pool.disconnect_all()

if __name__=="__main__":
    asyncio.run(main())

import http.client
import threading
import unittest
from http.server import ThreadingHTTPServer
import server

class ServerTest(unittest.TestCase):
    def setUp(self):
        self.state=server.State("test", "secret")
        self.http=ThreadingHTTPServer(("127.0.0.1",0),server.make_handler(self.state))
        self.thread=threading.Thread(target=self.http.serve_forever,daemon=True);self.thread.start()
    def tearDown(self):
        self.state.stop.set();self.http.shutdown();self.http.server_close();self.thread.join()
    def request(self,method,path,body=None,headers={}):
        c=http.client.HTTPConnection("127.0.0.1",self.http.server_port,timeout=2);c.request(method,path,body,headers);r=c.getresponse();data=r.read();c.close();return r.status,data
    def test_access_and_control_validation(self):
        self.assertEqual(self.request("GET","/wrong")[0],404)
        self.assertIn(b"DumbPlay",self.request("GET","/secret")[1])
        self.assertEqual(self.request("POST","/secret/control",'{"key":"up"}',{"Content-Type":"text/plain"})[0],415)
        self.assertEqual(self.request("POST","/secret/control",'{"key":"bad"}',{"Content-Type":"application/json"})[0],400)
        self.assertEqual(self.request("POST","/secret/control",'{"key":"up"}',{"Content-Type":"application/json"})[0],204)
        self.assertEqual(self.state.controls.get_nowait(),"up")
    def test_queue_overflow(self):
        for _ in range(30): self.state.controls.put_nowait("up")
        self.assertEqual(self.request("POST","/secret/control",'{"key":"up"}',{"Content-Type":"application/json"})[0],429)

if __name__ == "__main__": unittest.main()

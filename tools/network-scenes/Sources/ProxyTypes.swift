import Foundation

struct ProxyEndpoint: Equatable, Codable {
  var enabled: Bool
  var server: String
  var port: Int
  var authenticated: Bool
}

struct PAC: Equatable, Codable {
  var enabled: Bool
  var url: String
}

struct ProxySettings: Equatable, Codable {
  var http: ProxyEndpoint
  var https: ProxyEndpoint
  var socks: ProxyEndpoint
  var pac: PAC
  var discovery: Bool
  var bypass: [String]
}
